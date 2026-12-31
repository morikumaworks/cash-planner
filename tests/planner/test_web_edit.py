"""Exercise row editing through normal HTML forms and the HTMX response contract."""

import asyncio
from datetime import date, timedelta
from html import unescape
from io import StringIO
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from time import perf_counter
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

import httpx

from tests.planner.flow_fixture import set_months
from planner import calculate
from planner.db import open_database
from planner.loading import load_planner_data
from planner.reconciliation import pending
from planner.seed import seed_database
from planner.store import Change, UndoUnavailable, save_operation, undo_operation
from planner.web import create_app
from planner.web_chart import build_chart, chart_end
from planner.web_view import build_minimum_view
from tests.planner.test_web import BASE_URL, TODAY
from tests.planner.timing import quiet


ORIGIN = {"Origin": BASE_URL}
HX = {"HX-Request": "true", "X-Planner-Request": "17"}
MODAL = HX | {"X-Planner-Modal": "true"}


def hidden_fields(response):
    """Read hidden fields from the first POST form or a supplied form fragment."""
    form = re.search(r'<form\b[^>]*method="post"[^>]*>(.*?)</form>', response.text, re.S)
    body = form[1] if form else response.text
    result = {}
    for name, value in re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', body):
        if name == "selected":
            result.setdefault(name, []).append(unescape(value))
        else:
            result[name] = unescape(value)
    return result


def editor(response):
    return response.text.split('<section id="editor"', 1)[1].split("</section>", 1)[0]


def row_at(html, day):
    daily = html.split('id="daily-table"', 1)[1]
    return daily.split(f'<time datetime="{day}">', 1)[1].split("</tr>", 1)[0]


class EditTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "fictional.sqlite"
        with open_database(self.db, today=TODAY) as connection:
            connection.execute("UPDATE settings SET plan_end_month = '2026-12', round_unit_yen = 1")
            connection.executemany(
                """INSERT INTO accounts (code, name, active_from, active_to, planning, opening_on, opening_yen)
                   VALUES (?, ?, '2026-11-01', ?, 1, '2026-11-01', ?)""",
                [("a", "口座A", None, 1000), ("b", "口座B", None, 0), ("c", "終了口座", "2026-11-24", 0)],
            )
            connection.executemany(
                """INSERT INTO items (code, name, kind, active_from, active_to)
                   VALUES (?, ?, ?, '2026-11-01', ?)""",
                [("i", "架空の入金", "income", None), ("e", "架空の出金", "expense", None),
                 ("end", "終了項目", "expense", "2026-11-24")],
            )
            connection.execute(
                """INSERT INTO transfer_routes (from_account_id, to_account_id, priority, lead_days, enabled)
                   VALUES (1, 2, 1, 1, 1)"""
            )
        self.app = create_app(self.db, today=TODAY)

    def client(self, app=None):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app or self.app), base_url=BASE_URL)

    async def form(self, client, path, *, headers=None):
        page = await client.get(path, headers=headers)
        self.assertEqual(page.status_code, 200, page.text[:350])
        self.assertIn('method="post"', editor(page))
        return hidden_fields(page)

    async def preview(self, client, path, data, *, headers=None):
        result = await client.post(path, data=data, headers=ORIGIN | (headers or {}))
        self.assertEqual(result.status_code, 200, editor(result) if 'id="editor"' in result.text else result.text[:350])
        self.assertIn("確認して保存", editor(result))
        return result, hidden_fields(result) | {"step": "save"}

    async def save(self, client, path, operation, values=None, *, headers=None):
        data = await self.form(client, path, headers=headers)
        preview, payload = await self.preview(client, path, data | {"op": operation} | (values or {}),
                                              headers=headers)
        response = await client.post(path, data=payload, headers=ORIGIN | (headers or {}))
        self.assertEqual(response.status_code, 200 if headers else 303,
                         editor(response) if 'id="editor"' in response.text else response.text[:350])
        return response, preview

    @staticmethod
    def planned(day="2026-11-27", amount="50", **changes):
        return {"kind": "expense", "forecast_on": day, "forecast_yen": amount, "item_id": "2",
                "account_id": "2", "memo": ""} | changes

    def flows(self):
        return load_planner_data(self.db, today=TODAY).flows

    def database_value(self, sql):
        with open_database(self.db, today=TODAY) as connection:
            return connection.execute(sql).fetchone()[0]

    async def modal_save(self, client, path, values):
        page = await client.get(path, headers=MODAL)
        self.assertEqual(page.status_code, 200, page.text[:350])
        self.assertEqual(page.headers["X-Planner-Editor"], "true")
        self.assertIn('id="modal-title"', page.text)
        self.assertNotIn("<!doctype", page.text)
        preview = await client.post(path, data=hidden_fields(page) | values, headers=ORIGIN | MODAL)
        self.assertEqual(preview.status_code, 200, preview.text[:350])
        self.assertEqual(preview.headers["X-Planner-Editor"], "true")
        fields = hidden_fields(preview)
        self.assertIn("confirmed", fields)
        saved = await client.post(path, data=fields | {"step": "save"}, headers=ORIGIN | MODAL)
        self.assertEqual(saved.status_code, 200, saved.text[:350])
        self.assertEqual(saved.headers["X-Planner-Saved"], "true")
        self.assertIn('id="tab-content"', saved.text)
        self.assertNotIn('id="planner-dialog"', saved.text)
        self.assertNotIn("HX-Push-Url", saved.headers)
        return saved

    async def test_modal_row_balance_bulk_item_and_undo_workflows(self):
        async with self.client() as client:
            before = self.database_value("SELECT revision FROM settings")
            values = self.planned(str(TODAY), account_id="1")
            for path, fields in (
                ("/edit/new", {"op": "plan"} | values),
                ("/edit/bulk", {"op": "bulk", "selected": ["1:1"]}),
                ("/edit/1", {"op": "clear"}),
                ("/edit/1", {"op": "as_planned"}),
                ("/edit/1", {"op": "actual", "actual_on": str(TODAY), "actual_yen": "55"}),
                ("/edit/1", {"op": "none", "actual_on": str(TODAY)}),
                ("/edit/1", {"op": "clear"}),
                ("/edit/1", {"op": "exclude"}),
                ("/edit/1", {"op": "restore"}),
                ("/edit/balance:1:2026-11-24", {"op": "adjust", "account_id": "1",
                                                "observed_on": str(TODAY), "observed_yen": "990"}),
                ("/edit/1", {"op": "actual", "actual_on": str(TODAY), "actual_yen": "60"}),
                ("/edit/balance:1:2026-11-24", {"op": "ack", "account_id": "1",
                                                "observed_on": str(TODAY), "observed_yen": "990"}),
                ("/edit/balance:1:2026-11-24", {"op": "cancel_adjustment", "account_id": "1",
                                                "observed_on": str(TODAY)}),
                ("/edit/item?view=settings", {"op": "item", "kind": "expense", "name": "架空項目"}),
                ("/edit/transfer?view=overview", {"op": "plan", "kind": "transfer",
                                                 "account_id": "1", "to_account_id": "2",
                                                 "forecast_on": "2026-11-29", "forecast_yen": "10"}),
            ):
                with self.subTest(path=path, operation=fields["op"]):
                    saved = await self.modal_save(client, path, fields)
                    self.assertIn('id="undo-action"', saved.text)
                    # The menu is not part of what such a save replaces, so it comes along.
                    self.assertRegex(saved.text, r'<div id="undo-menu" hx-swap-oob="true">\s+<a [^>]*href="/edit/undo/%d\?' %
                                     self.database_value("SELECT revision FROM settings"))
            revision = self.database_value("SELECT revision FROM settings")
            self.assertEqual(revision, before + 15)
            undo = f"/edit/undo/{revision}?view=overview"
            page = await client.get(undo, headers=MODAL)
            self.assertIn("取消を確認", page.text)
            response = await client.post(undo, data=hidden_fields(page), headers=ORIGIN | MODAL)
            self.assertEqual(response.headers["X-Planner-Saved"], "true")
            self.assertIn("直前の操作を取り消しました", response.text)
            self.assertRegex(response.text, r'<div id="undo-menu" hx-swap-oob="true">\s+<button [^>]*disabled')
            self.assertFalse(any(flow.kind == "transfer" for flow in self.flows()))
            with open_database(self.db, today=TODAY) as connection:
                connection.execute("""INSERT INTO accounts (code, name, active_from, planning)
                                      VALUES ('unknown', '架空未設定', '2026-11-01', 1)""")
            await self.modal_save(client, "/edit/opening:4",
                                  {"op": "opening", "account_id": "4", "observed_on": str(TODAY),
                                   "observed_yen": "500"})

    async def test_quick_save_shared_contract_and_confirmation_boundaries(self):
        async with self.client() as client:
            new = "/edit/new:expense:2026-11-27"
            initial = await client.get(new, headers=MODAL)
            self.assertIn('name="forecast_on" max="2026-12-31" value="2026-11-27"', initial.text)
            fields = hidden_fields(initial) | self.planned(memo="架空メモ") | {"op": "save_plan"}
            invalid = await client.post(new, data=fields | {"forecast_yen": "誤入力"}, headers=ORIGIN | MODAL)
            self.assertEqual(invalid.status_code, 422)
            self.assertIn('value="誤入力"', invalid.text)
            self.assertIn("架空メモ", invalid.text)
            rejected = await client.post(new, data=fields, headers=MODAL)
            self.assertEqual(rejected.status_code, 403)
            self.assertEqual(rejected.headers["X-Planner-Modal-Error"], "true")
            self.assertIn("更新元を確認できません", rejected.text)
            first, replay = await asyncio.gather(
                client.post(new, data=fields, headers=ORIGIN | MODAL),
                client.post(new, data=fields, headers=ORIGIN | MODAL),
            )
            for response in (first, replay):
                self.assertEqual(response.headers["X-Planner-Saved"], "true")
                self.assertIn("保存しました", response.text)
                self.assertIn(">取り消す</a>", response.text)
            conflict = await client.post(new, data=fields | {"memo": "競合した入力"}, headers=ORIGIN | MODAL)
            self.assertEqual(conflict.status_code, 409)
            self.assertIn("競合した入力", conflict.text)
            self.assertEqual(len(self.flows()), 1)

            row = "/edit/1"
            fields = hidden_fields(await client.get(row)) | {"op": "save_plan"}
            shifted = await client.post(row, data=fields | self.planned(str(TODAY)), headers=ORIGIN | MODAL)
            self.assertIn("confirmed", hidden_fields(shifted))
            self.assertEqual(str(self.flows()[0].forecast_on), "2026-11-27")
            same_side = await client.post(row, data=fields | self.planned("2026-11-28"), headers=ORIGIN)
            self.assertEqual(same_side.status_code, 303)
            self.assertEqual(str(self.flows()[0].forecast_on), "2026-11-28")

            await self.modal_save(client, row, {"op": "actual", "actual_on": str(TODAY), "actual_yen": "50"})
            confirmed = await client.post(row, data=hidden_fields(await client.get(row)) |
                                          self.planned() | {"op": "save_plan"}, headers=ORIGIN | MODAL)
            self.assertEqual(confirmed.status_code, 422)
            self.assertIn("確定を外してください", confirmed.text)

            transfer = {"op": "save_plan", "kind": "transfer", "account_id": "1", "to_account_id": "2",
                        "forecast_on": "2026-11-27", "forecast_yen": "10"}
            path = "/edit/new:transfer:2026-11-27"
            added = await client.post(path, data=hidden_fields(await client.get(path)) | transfer,
                                      headers=ORIGIN | MODAL)
            self.assertEqual(added.headers["X-Planner-Saved"], "true")
            path = "/edit/2"
            changed = await client.post(path, data=hidden_fields(await client.get(path)) |
                                        transfer | {"account_id": "2", "to_account_id": "1"}, headers=ORIGIN | MODAL)
            self.assertIn("confirmed", hidden_fields(changed))
            self.assertEqual(self.flows()[-1].to_account_id, 2)

    async def test_direct_row_form_saves_by_navigation(self):
        async with self.client() as client:
            await self.save(client, "/edit/new", "plan", self.planned())
            page = await client.get("/edit/1")
            self.assertNotIn("hx-post", editor(page))
            self.assertIn('action="/edit/1?', editor(page))
            payload = hidden_fields(page) | self.planned(amount="55") | {"op": "save_plan"}
            response = await client.post("/edit/1", data=payload, headers=ORIGIN, follow_redirects=True)
            self.assertEqual([item.status_code for item in response.history], [303])
            self.assertEqual(response.url.path, "/daily")
            self.assertNotIn('name="version"', response.text)
            self.assertNotIn('data-edit-open', response.text)
            self.assertEqual(self.flows()[0].forecast_yen, 55)

    async def test_cell_addition_checks_changed_defaults_only_on_or_before_today(self):
        transfer = {"kind": "transfer", "to_account_id": "2", "account_id": "1"}
        scenarios = (
            (str(TODAY), self.planned(str(TODAY)), False),
            (str(TODAY), self.planned(str(TODAY)) | transfer, True),
            ("2026-11-27", self.planned(str(TODAY)), True),
            ("2026-11-27", self.planned("2026-11-28") | transfer, False),
        )
        async with self.client() as client:
            for initial, values, confirm in scenarios:
                with self.subTest(initial=initial, kind=values["kind"], on=values["forecast_on"]):
                    path = f"/edit/new:expense:{initial}"
                    page = await client.get(path, headers=MODAL)
                    revision = self.database_value("SELECT revision FROM settings")
                    saved = await client.post(path, data=hidden_fields(page) | values | {"op": "save_plan"},
                                              headers=ORIGIN | MODAL)
                    self.assertEqual(saved.status_code, 200)
                    self.assertEqual("confirmed" in hidden_fields(saved), confirm)
                    self.assertEqual(self.database_value("SELECT revision FROM settings"),
                                     revision + (0 if confirm else 1))

    async def test_payday_and_earlier_proposal_save_directly_and_can_be_undone(self):
        with open_database(self.db, today=TODAY) as connection:
            connection.execute("""INSERT INTO flows (kind, item_id, account_id, forecast_on, forecast_yen, payday)
                                  VALUES ('income', 1, 1, '2026-11-27', 50, 1)""")
            set_months(connection)
            connection.execute("""INSERT INTO flows (kind, account_id, to_account_id, forecast_on, forecast_yen, origin)
                                  VALUES ('transfer', 1, 2, '2026-11-27', 50, 'proposal')""")
        before = self.flows()
        async with self.client() as client:
            for id_, values, message, headers in (
                (1, self.planned("2026-11-28", item_id="1", kind="income"),
                 "保存しました", {}),
                (2, self.planned("2026-11-28", account_id="1", to_account_id="2", kind="transfer"),
                 "登録した移動を変更しました", MODAL),
            ):
                path = f"/edit/{id_}"
                page = await client.get(path, headers=headers)
                payload = hidden_fields(page) | values | {"op": "save_plan"}
                saved = await client.post(path, data=payload, headers=ORIGIN | headers, follow_redirects=True)
                replay = await client.post(path, data=payload, headers=ORIGIN | headers, follow_redirects=True)
                self.assertEqual(saved.status_code, 200)
                self.assertEqual(replay.status_code, 200)
                self.assertIn(message, saved.text)
                self.assertIn(message, replay.text)
                self.assertEqual(str(self.flows()[id_ - 1].forecast_on), "2026-11-28")
                undo_path = unescape(re.search(r'href="([^"]+)" id="undo-action"', saved.text)[1])
                undo = await client.get(undo_path, headers=MODAL)
                result = await client.post(undo_path, data=hidden_fields(undo), headers=ORIGIN | MODAL)
                self.assertEqual(result.headers["X-Planner-Saved"], "true")
                self.assertEqual(self.flows(), before)

    async def test_conflicts_share_read_only_display(self):
        async with self.client() as client:
            await self.save(client, "/edit/new", "plan", self.planned())
            fixtures = (
                ("/edit/1", {"memo": "<架空>", "op": "save_plan"}, "&lt;架空&gt;"),
                ("/edit/balance:1", {"observed_yen": "7654", "op": "adjust"}, "7654"),
            )
            for path, values, display in fixtures:
                for headers in ({}, MODAL):
                    with self.subTest(path=path, modal=bool(headers)):
                        response = await client.post(path, data=values | {
                            "snapshot": f"{TODAY}:0", "key": "a" * 32,
                        }, headers=ORIGIN | headers)
                        self.assertEqual(response.status_code, 409)
                        self.assertIn("画面全体を再読み込み", response.text)
                        self.assertIn(display, response.text)
                        self.assertNotRegex(response.text, r'<(?:form|button)\b|name="(?:snapshot|key|version)"')
                        self.assertNotIn("a" * 32, response.text)

    async def test_cell_accessible_names_include_states_and_balance_adjustment(self):
        with open_database(self.db, today=TODAY) as connection:
            connection.executemany(
                """INSERT INTO flows (kind, item_id, account_id, forecast_on, forecast_yen,
                                      actual_state, actual_on, actual_yen)
                   VALUES ('expense', 2, 1, ?, 50, ?, ?, ?)""",
                [("2026-11-21", "none", "2026-11-21", 0),
                 ("2026-11-22", "confirmed", "2026-11-22", 50),
                 ("2026-11-23", "pending", None, None),
                 ("2026-11-25", "pending", None, None)],
            )
            set_months(connection)
        async with self.client() as client:
            await self.save(client, "/edit/balance:1:2026-11-24", "adjust",
                            {"account_id": "1", "observed_on": str(TODAY), "observed_yen": "925"})
            page = await client.get("/daily?days=all")
            for on, state in (("21", "なし"), ("22", "実績"), ("23", "仮"), ("25", "予測")):
                self.assertRegex(row_at(page.text, f"2026-11-{on}"),
                                 rf'id="cell-2026-11-{on}-expense"[^>]+aria-label="[^"]+ {state}"')
            self.assertRegex(row_at(page.text, str(TODAY)),
                             r'id="cell-2026-11-24-balance-1"[^>]+aria-label="[^"]+残高合わせ \+25円"')

    async def test_cell_details_prefills_and_accessibility_structure(self):
        with open_database(self.db, today=TODAY) as connection:
            connection.execute("UPDATE accounts SET opening_on = NULL, opening_yen = NULL WHERE id = 2")
        async with self.client() as client:
            await self.save(client, "/edit/new", "plan", self.planned(str(TODAY), account_id="1"))
            moving = await client.get("/daily")
            self.assertIn("11/25〜30 動きなし", moving.text)
            full = await client.get("/daily?days=all")
            self.assertIn('<dialog id="planner-dialog" aria-labelledby="modal-title">', full.text)
            self.assertIn('id="discard-title" tabindex="-1"', full.text)
            css = (await client.get("/static/planner.css")).text
            self.assertRegex(css, r"@media \(max-width: 36rem\)\s*\{\s*#planner-dialog")
            self.assertRegex(css, r"#planner-dialog\s*\{[^}]*max-height:[^}]*overflow: auto")
            self.assertIn(".cell-action:focus-visible", css)

            today_row = row_at(full.text, str(TODAY))
            self.assertRegex(today_row, r'id="cell-2026-11-24-expense"[^>]+aria-label="[^"]+50円 仮"[^>]+hx-get="/edit/1\?')
            next_row = row_at(full.text, "2026-11-25")
            for kind, label in (("income", "収入"), ("expense", "支出"), ("transfer", "資金移動")):
                path = f"/edit/new:{kind}:2026-11-25"
                self.assertIn(f'hx-get="{path}?', next_row)
                self.assertIn(f'aria-label="2026-11-25 {label} 追加"', next_row)
                for headers in ({}, MODAL):
                    form = await client.get(path, headers=headers)
                    self.assertEqual(form.status_code, 200)
                    self.assertIn('value="2026-11-25"', form.text)
                    self.assertRegex(form.text, rf'<option value="{kind}" selected>')
            self.assertNotIn('id="cell-2026-11-25-balance-3"', next_row)
            self.assertIn("期間外", next_row)

            for headers in ({}, MODAL):
                detail = await client.get("/edit/cell:balance:2026-11-24:1", headers=headers)
                for expected in ("前日残高", "1,000円", "当日の増減", "-50円", "日末残高", "950円",
                                 "下限との差", "/edit/balance:1:2026-11-24?"):
                    self.assertIn(expected, detail.text)
                unknown = await client.get("/edit/cell:balance:2026-11-24:2", headers=headers)
                self.assertIn("期首残高が設定されていません", unknown.text)
                self.assertIn("/edit/opening:2?", unknown.text)
                outside = await client.get("/edit/cell:balance:2026-11-25:3", headers=headers)
                self.assertEqual(outside.status_code, 404)
            future = await client.get("/edit/cell:balance:2026-11-25:1", headers=MODAL)
            self.assertNotIn("/edit/balance:1:2026-11-25?", future.text)

    async def test_plain_future_today_past_edit_actual_exclude_restore(self):
        async with self.client() as client:
            added, preview = await self.save(client, "/edit/new", "plan", self.planned(amount="１，２３４"))
            self.assertIn("1,234円", editor(preview))
            self.assertIn('name="step" value="back"', editor(preview))
            month = await client.get(added.headers["location"])
            self.assertIn("/edit/1?", row_at(month.text, "2026-11-27"))
            _, shift = await self.save(client, "/edit/1", "plan",
                                       self.planned("2026-11-24", "150", memo="架空メモ"))
            self.assertIn("予定の変更", editor(shift))
            self.assertIn("2026-11-24 仮", editor(shift))
            _, actual = await self.save(client, "/edit/1", "actual",
                                        {"actual_on": "2026-11-23", "actual_yen": "120"})
            self.assertIn("2026-11-23 実績 120円", editor(actual))
            first, = self.flows()
            self.assertEqual((first.forecast_on, first.forecast_yen, first.actual_on, first.actual_yen),
                             (TODAY, 150, TODAY - timedelta(days=1), 120))
            self.assertIn("/edit/1?", row_at((await client.get("/daily")).text, "2026-11-23"))

            confirmed = await self.form(client, "/edit/1")
            for operation in ("plan", "exclude"):
                rejected = await client.post("/edit/1", headers=ORIGIN, data=confirmed | {"op": operation})
                self.assertEqual(rejected.status_code, 422)
                self.assertIn("確定を外してください", editor(rejected))
            await self.save(client, "/edit/1", "actual", {"actual_on": str(TODAY), "actual_yen": "121"})
            _, clear = await self.save(client, "/edit/1", "clear")
            self.assertIn("2026-11-24 仮 150円", editor(clear))
            await self.save(client, "/edit/1", "plan", self.planned("2026-11-28", "140"))
            await self.save(client, "/edit/1", "exclude")
            self.assertNotIn("/edit/1?", (await client.get("/daily")).text)
            self.assertIn("/edit/1?", editor(await client.get("/edit/excluded")))
            settings = await client.get("/settings")
            excluded = settings.text.split('id="excluded-heading"', 1)[1]
            restore = unescape(re.search(r'href="(/edit/1\?[^"]+)"', excluded)[1])
            saved, _ = await self.save(client, restore, "restore", headers=HX)
            self.assertTrue(saved.headers["HX-Replace-Url"].startswith("/settings?"))
            self.assertIn('aria-current="page">設定', saved.text)
            self.assertNotIn('id="daily"', saved.text)
            self.assertNotIn("/edit/1?", saved.text)
            self.assertIn("/edit/1?", row_at((await client.get("/daily")).text, "2026-11-28"))
            await self.save(client, "/edit/1", "none", {"actual_on": str(TODAY)})
            first, = self.flows()
            self.assertEqual((first.actual_state, first.actual_yen, first.forecast_yen), ("none", 0, 140))
            html = (await client.get("/daily")).text
            self.assertIn('class="category">なし', row_at(html, str(TODAY)))
            self.assertNotIn("2026-11-28", html.split('id="daily-table"', 1)[1].split('</table>', 1)[0])
            await self.save(client, "/edit/1", "clear")
            await self.save(client, "/edit/1", "plan", self.planned("2026-11-23", "90"))
            await self.save(client, "/edit/1", "as_planned")
            self.assertEqual(self.flows()[0].actual_yen, 90)
        self.assertEqual(self.database_value("SELECT version FROM flows WHERE id = 1"), 12)

    async def test_early_and_delayed_actual_dates_with_new_actual(self):
        async with self.client() as client:
            await self.save(client, "/edit/new", "plan", self.planned())
            await self.save(client, "/edit/1", "actual", {"actual_on": str(TODAY), "actual_yen": "49"})
            await self.save(client, "/edit/new", "plan", self.planned("2026-11-22"))
            await self.save(client, "/edit/2", "actual", {"actual_on": str(TODAY), "actual_yen": "51"})
            await self.save(client, "/edit/new", "actual", self.planned(
                str(TODAY), "52", kind="income", item_id="1", account_id="1"))
            await self.save(client, "/edit/transfer", "actual", self.planned(
                "2026-11-23", "20", kind="transfer", account_id="1", to_account_id="2"))
        early, late, income, transfer = self.flows()
        self.assertGreater(early.forecast_on, early.actual_on)
        self.assertLess(late.forecast_on, late.actual_on)
        self.assertEqual((income.kind, income.forecast_yen, income.actual_yen), ("income", 0, 52))
        self.assertEqual((transfer.forecast_yen, transfer.actual_yen), (20, 20))

    async def test_bulk_selection_zero_and_multi_entry_cell(self):
        async with self.client() as client:
            for day, amount in (("2026-11-23", "30"), ("2026-11-24", "20"),
                                ("2026-11-24", "0"), ("2026-11-25", "1")):
                await self.save(client, "/edit/new", "plan", self.planned(day, amount))
            page = await client.get("/daily")
            cell = row_at(page.text, str(TODAY))
            self.assertIn("2件の内訳", cell)
            self.assertIn('/edit/cell:expense:2026-11-24?', cell)
            detail = await client.get("/edit/cell:expense:2026-11-24", headers=MODAL)
            for value in ("/edit/2?", "/edit/3?"):
                self.assertIn(value, detail.text)
            bulk = await client.get("/edit/bulk")
            self.assertEqual(re.findall(r'name="selected" value="([^"]+)"', editor(bulk)), ["1:1", "2:1"])
            _, confirmation = await self.save(client, "/edit/bulk", "bulk", {"selected": ["1:1", "2:1"]})
            for expected in ("2件", "合計 50円", "2026-11-23", "30円", "2026-11-24", "20円"):
                self.assertIn(expected, editor(confirmation))
            self.assertEqual([(row.actual_state, row.actual_yen) for row in self.flows()],
                             [("confirmed", 30), ("confirmed", 20), ("pending", None), ("pending", None)])
            self.assertEqual(self.database_value("SELECT revision FROM settings"), 5)

    async def test_input_errors_active_options_and_escaped_item_and_memo(self):
        async with self.client() as client:
            original = await self.form(client, "/edit/new")
            for data, message in (
                (self.planned("2026-10-31"), "有効期間内"),
                (self.planned("2027-01-01"), "計画末"),
                (self.planned(account_id="3"), "有効期間内"),
                (self.planned(item_id="3"), "有効期間内"),
                (self.planned(item_id="1"), "種類と日付"),
                (self.planned(amount="1,23"), "整数"),
                (self.planned(amount="-1"), "整数"),
                (self.planned(amount="1.5"), "整数"),
                (self.planned(kind="income", item_id="1", account_id="1",
                              amount=str(2**63 - 1)), "計算できる範囲"),
                (self.planned(day="20261124"), "日付"),
                (self.planned(kind="transfer", account_id="1", to_account_id="3"), "有効期間内"),
                (self.planned(kind="transfer", account_id="2", to_account_id="2"), "別々"),
                (self.planned(kind="transfer", account_id="1", to_account_id="2", amount="0"), "1円以上"),
            ):
                reply = await client.post("/edit/new", data=original | data | {"op": "plan"}, headers=ORIGIN)
                self.assertEqual(reply.status_code, 422, data)
                self.assertIn(message, editor(reply))
                self.assertIn(f'value="{data["forecast_yen"]}"', editor(reply))
            refreshed = await client.post("/edit/new", data=original | self.planned() | {"step": "options"},
                                          headers=ORIGIN)
            self.assertIn('value="3" data-start="2026-11-01" data-end="2026-11-24" hidden disabled',
                          editor(refreshed))
            reload_form = await client.post("/edit/new", headers=ORIGIN,
                                            data=original | self.planned(kind="income") | {"step": "options"})
            self.assertRegex(editor(reload_form), r'<option value="1" data-kind="income"[^>]+>架空の入金')
            self.assertNotIn('data-kind="income" data-start="2026-11-01" data-end="" hidden',
                             editor(reload_form))
            future, _ = await self.save(client, "/edit/new", "plan", self.planned())
            original = await self.form(client, "/edit/1")
            for on, amount, expected in (("2026-11-25", "9", "今日以前"), (str(TODAY), "0", "1円以上")):
                rejected = await client.post("/edit/1", headers=ORIGIN,
                                             data=original | {"op": "actual", "actual_on": on, "actual_yen": amount})
                self.assertEqual(rejected.status_code, 422)
                self.assertIn(expected, editor(rejected))
            hx_invalid = await client.post("/edit/1", headers=ORIGIN | HX, data=original | {
                "op": "actual", "actual_on": str(TODAY), "actual_yen": "架空入力",
            })
            self.assertEqual(hx_invalid.status_code, 422)
            self.assertEqual(hx_invalid.headers["X-Planner-Editor"], "true")
            self.assertIn('value="架空入力"', editor(hx_invalid))
            self.assertEqual(future.status_code, 303)
            name = '<b>架空名</b>'
            await self.save(client, "/edit/item", "item", {"category": "saving", "kind": "expense", "name": name})
            self.assertEqual(self.database_value("SELECT category FROM items WHERE id=4"), "saving")
            self.assertIn("積立", (await client.get("/settings")).text)
            await self.save(client, "/edit/new", "plan", self.planned(
                item_id="4", memo='<img src=x onerror="x">\r\n架空の次行'))
            html = (await client.get("/edit/2")).text
            self.assertIn("&lt;b&gt;架空名&lt;/b&gt;", html)
            self.assertIn("&lt;img src=x onerror=&#34;x&#34;&gt;\n架空の次行", editor(await client.get("/edit/2")))
            self.assertNotIn("<img src=x", html)

    async def test_hx_save_refreshes_current_tab_and_both_transfer_legs(self):
        path = "/edit/transfer?month=2026-11&days=all&span=6&account=2"
        async with self.client() as client:
            await self.save(client, "/edit/new", "plan", self.planned("2026-11-27", "130"))
            response, confirmation = await self.save(client, path, "plan", self.planned(
                "2026-11-26", "100", kind="transfer", account_id="1", to_account_id="2"), headers=HX)
            self.assertIn("元口座の出金と先口座の入金を同時", editor(confirmation))
            self.assertEqual(response.headers["X-Planner-Snapshot"], "2026-11-24:2")
            self.assertEqual(response.headers["X-Planner-Request"], "17")
            self.assertEqual(response.headers["X-Planner-Saved"], "true")
            self.assertNotIn("<!doctype", response.text)
            self.assertIn("保存しました", response.text)
            self.assertEqual(response.text.count('>取り消す</a>'), 1)
            self.assertNotIn('id="chart"', response.text)
            self.assertNotIn('id="minimum"', response.text)
            reread = await client.get(response.headers["HX-Replace-Url"])
            for region in ("waiting", "daily", "monthly"):
                start = f'id="{region}"'
                fragment = lambda body: body.split(start, 1)[1].split("</section>", 1)[0]
                self.assertEqual(fragment(response.text), fragment(reread.text))
            full = response.text
            overview = await client.get("/overview?span=6&account=2")

        data = load_planner_data(self.db, today=TODAY)
        plan = calculate(data.accounts, data.flows, data.adjustments, today=TODAY,
                         display_start=date(2026, 11, 1), plan_end=data.plan_end)
        day = date(2026, 11, 26)
        legs = [leg for cell in plan.cells[day].values() for leg in cell.legs if leg.flow_id == 2]
        self.assertEqual([leg.yen for leg in legs], [-100, 100])
        row = row_at(full, str(day))
        self.assertIn("/edit/2?", row)
        self.assertEqual(re.findall(r'<span class="(?:un)?changed">([^<]+)', row), ["900", "100"])
        graph = build_chart(plan, data.accounts[1], TODAY, chart_end(TODAY, data.plan_end, "6"))
        self.assertIn(f'd="{graph["registered"]}"', overview.text)
        month = plan.monthly_cash_flow[date(2026, 11, 1)]
        self.assertEqual((month.income_yen, month.expense_yen, month.net_yen), (0, 130, -130))
        living = full.split('id="monthly-table"', 1)[1].split('scope="row">生活資金合計</th>', 1)[1].split("</tr>", 1)[0]
        self.assertEqual(re.findall(r'<td class="amount">([^<]+)</td>', living)[-3:], ["0", "130", "-130"])

    async def test_transfer_edit_exclude_restore_updates_both_sides(self):
        async with self.client() as client:
            past = self.planned("2026-11-24", "30", kind="transfer", account_id="1", to_account_id="3")
            await self.save(client, "/edit/new", "plan", past)
            await self.save(client, "/edit/1", "plan", self.planned(
                "2026-11-26", "40", kind="transfer", account_id="1", to_account_id="2"))

            def balances(on):
                data = load_planner_data(self.db, today=TODAY)
                result = calculate(data.accounts, data.flows, data.adjustments, today=TODAY,
                                   display_start=TODAY, plan_end=data.plan_end)
                return [cell.balance.yen for cell in result.cells[date.fromisoformat(on)].values()]

            self.assertEqual(balances("2026-11-24"), [1000, 0, 0])
            self.assertEqual(balances("2026-11-26"), [960, 40, None])
            await self.save(client, "/edit/1", "exclude")
            self.assertEqual(balances("2026-11-26"), [1000, 0, None])
            await self.save(client, "/edit/1", "restore")
            self.assertEqual(balances("2026-11-26"), [960, 40, None])

    async def test_conflicts_replay_confirmation_version_and_two_tabs(self):
        async with self.client() as a, self.client() as b:
            first, second = await self.form(a, "/edit/new"), await self.form(b, "/edit/new")
            _, first_save = await self.preview(a, "/edit/new", first | self.planned() | {"op": "plan"})
            _, second_save = await self.preview(b, "/edit/new", second | self.planned(
                amount="73", memo="架空の別タブ") | {"op": "plan"})
            tampered = await a.post("/edit/new", headers=ORIGIN, data=first_save | {"forecast_yen": "55"})
            self.assertEqual(tampered.status_code, 409)
            self.assertEqual(self.flows(), ())
            results = await asyncio.gather(*(client.post("/edit/new", headers=ORIGIN, data=first_save)
                                             for client in (a, b)))
            self.assertEqual([response.status_code for response in results], [303, 303])
            stale = await b.post("/edit/new", headers=ORIGIN | HX, data=second_save)
            self.assertEqual(stale.status_code, 409)
            self.assertIn("データの版が変わりました", editor(stale))
            self.assertIn("架空の別タブ", editor(stale))
            self.assertIn("<dd>73</dd>", editor(stale))

            version = await self.form(a, "/edit/1", headers=HX)
            invalid = await a.post("/edit/1", headers=ORIGIN | HX,
                                   data=version | self.planned() | {"op": "plan", "version": "2"})
            self.assertEqual(invalid.status_code, 409)
            _, conflicting_payload = await self.preview(a, "/edit/1", version | self.planned(amount="51") | {"op": "plan"})
            with open_database(self.db, today=TODAY) as connection:
                connection.execute("UPDATE flows SET version = version + 1")
            late = await a.post("/edit/1", headers=ORIGIN | HX, data=conflicting_payload)
            self.assertEqual(late.status_code, 409)
            self.assertEqual(len(self.flows()), 1)

    async def test_business_day_changes_between_preview_and_store(self):
        day = TODAY

        class Instant:
            def date(self):
                return day

        with patch("planner.web.datetime") as clock, patch("planner.store.business_day", lambda: day):
            clock.now.return_value = Instant()
            app = create_app(self.db)
            async with self.client(app) as client:
                original = await self.form(client, "/edit/new")
                _, payload = await self.preview(client, "/edit/new", original | self.planned() | {"op": "plan"})
                day += timedelta(days=1)
                result = await client.post("/edit/new", headers=ORIGIN, data=payload)
                self.assertEqual(result.status_code, 409)
                self.assertIn("業務日が変わりました", editor(result))
            self.assertEqual(self.flows(), ())

    async def test_csrf_host_get_and_physical_log_non_disclosure(self):
        async with self.client() as client:
            original = await self.form(client, "/edit/new")
            data = original | self.planned(memo="架空の非公開文字列") | {"op": "plan"}
            for headers in ({}, {"Origin": "null", "Referer": BASE_URL + "/"},
                            {"Origin": "http://localhost:8896", "Referer": BASE_URL + "/"},
                            {"Referer": BASE_URL + ".invalid/"},
                            [("Origin", BASE_URL), ("Origin", BASE_URL)]):
                result = await client.post("/edit/new", data=data, headers=headers)
                self.assertEqual(result.status_code, 403)
                self.assertIn("更新元を確認できません", result.text)
                self.assertNotIn(data["memo"], result.text)
            rejected = await client.post("/edit/new", data=data, headers=ORIGIN | {"Host": "invalid.test"})
            self.assertEqual(rejected.status_code, 400)
            get = await client.get("/edit/new?" + urlencode(data))
            self.assertEqual(get.status_code, 400)
            self.assertEqual(self.flows(), ())
            referer = await client.post("/edit/new", data=data, headers={"Referer": BASE_URL + "/edit/new"})
            self.assertIn("確認して保存", editor(referer))
            failure = RuntimeError(f'{self.db} {data["memo"]}')
            out, err = StringIO(), StringIO()
            with patch("planner.web.save_operation", side_effect=failure), patch("sys.stdout", out), patch("sys.stderr", err):
                with self.assertLogs(level="INFO") as logs:
                    result = await client.post("/edit/new", headers=ORIGIN,
                                               data=hidden_fields(referer) | {"step": "save"})
            self.assertTrue(all(record.name == "httpx" for record in logs.records))
            self.assertEqual(result.status_code, 500)
            for output in (result.text, out.getvalue(), err.getvalue(), "\n".join(logs.output)):
                self.assertNotIn(str(self.db), output)
                self.assertNotIn(data["memo"], output)

    async def test_measure_10000_rows_save_and_partial_response(self):
        quiet(self)
        with open_database(self.db, today=TODAY) as connection:
            connection.execute("UPDATE settings SET plan_end_month = '2028-12'")
            connection.execute("UPDATE accounts SET active_from = '2026-01-01', opening_on = '2026-01-01'")
            connection.execute("UPDATE items SET active_from = '2026-01-01'")
            first = date(2026, 1, 1)
            connection.executemany(
                """INSERT INTO flows (kind, item_id, account_id, forecast_on, forecast_yen)
                   VALUES ('income', 1, 1, ?, 100)""",
                [(str(first + timedelta(days=index * 1095 // 10000)),) for index in range(10000)],
            )
            set_months(connection)
        timings = []
        async with self.client() as client:
            for amount in (1, 2, 3):
                path = "/edit/9000?month=2026-11&span=all&days=all&account=1"
                data = await self.form(client, path, headers=HX)
                _, payload = await self.preview(client, path, data | self.planned(
                    account_id="1", item_id="1", kind="income", amount=str(amount)) | {"op": "plan"}, headers=HX)
                started = perf_counter()
                result = await client.post(path, data=payload, headers=ORIGIN | HX)
                timings.append(perf_counter() - started)
                self.assertEqual(result.status_code, 200)
                self.assertIn('id="waiting"', result.text)
        self.assertLessEqual(max(timings), 1.0, timings)
        print("10,000 rows / 3 years / ASGI POST save and partial response: "
              + ", ".join(f"{elapsed:.3f}s" for elapsed in timings))

    async def test_reconciliation_retroactive_edits_and_same_day_update(self):
        async with self.client() as client:
            first = self.planned("2026-11-22", "60", account_id="1")
            second = self.planned("2026-11-23", "40", account_id="1")
            await self.save(client, "/edit/new", "plan", first)
            await self.save(client, "/edit/new", "plan", second)
            path = "/edit/balance:1:2026-11-24"
            month = await client.get("/daily?days=all")
            self.assertIn('/edit/cell:balance:2026-11-24:1?', month.text)
            detail = await client.get("/edit/cell:balance:2026-11-24:1")
            self.assertIn('/edit/balance:1:2026-11-24?', detail.text)
            self.assertNotIn(path, row_at(month.text, str(TODAY)))
            values = {"account_id": "1", "observed_on": str(TODAY), "observed_yen": "1,000"}
            response, preview = await self.save(client, path, "adjust", values)
            self.assertIn("口座A<br>日末残高", preview.text)
            self.assertIn("現在の計算残高 900円", editor(preview))
            self.assertIn("直前の観測以降の「仮」の行 2件", editor(preview))
            self.assertIn("2026-11-22 架空の出金（口座A） -60円", editor(preview))
            self.assertIn("2026-11-23 架空の出金（口座A） -40円", editor(preview))
            self.assertIn("残高合わせ</span> +100", row_at((await client.get(response.headers["location"])).text, str(TODAY)))

            await self.save(client, path, "adjust", values | {"observed_yen": "1020"})
            self.assertEqual(self.database_value("SELECT delta_yen FROM balance_adjustments"), 120)
            self.assertEqual(self.database_value("SELECT COUNT(*) FROM balance_adjustments"), 1)
            await self.save(client, path, "adjust", values)

            for row, op, fields, current in (
                (1, "none", {"actual_on": "2026-11-22"}, 60),
                (2, "exclude", {}, 100),
                (2, "restore", {}, 60),
                (2, "actual", {"actual_on": "2026-11-23", "actual_yen": "10"}, 90),
                (2, "clear", {}, 60),
                (2, "none", {"actual_on": "2026-11-23"}, 100),
            ):
                saved, preview = await self.save(client, f"/edit/{row}", op, fields, headers=HX)
                for html in (editor(preview), saved.text):
                    self.assertIn("再照合が必要", html)
                    self.assertIn(f"今の差 +{current}円", html)
                self.assertEqual(self.database_value("SELECT delta_yen FROM balance_adjustments"), 100)
            self.assertIn("1,100", row_at(saved.text, str(TODAY)))
            acked, _ = await self.save(client, path, "ack", values, headers=HX)
            self.assertNotIn("再照合が必要", acked.text)
            self.assertEqual(self.database_value("SELECT delta_yen FROM balance_adjustments"), 100)
            self.assertEqual(self.database_value("SELECT discrepancy_ack_yen FROM balance_adjustments"), 100)

            saved, preview = await self.save(client, path, "adjust", values, headers=HX)
            self.assertIn("同日の調整を除いた計算残高 1,000円", preview.text)
            self.assertIn("一致", preview.text)
            self.assertEqual(self.database_value("SELECT delta_yen FROM balance_adjustments"), 0)
            self.assertNotIn("再照合が必要", saved.text)
            detail = await client.get("/edit/cell:balance:2026-11-24:1")
            self.assertIn("観測額 1,000円", detail.text)

            await self.save(client, path, "adjust", values | {"observed_yen": "1300"})
            _, preview = await self.save(client, path, "cancel_adjustment", values)
            self.assertIn("観測と調整を削除", editor(preview))
            self.assertEqual(self.database_value("SELECT COUNT(*) FROM balance_adjustments"), 0)
            self.assertIn("1,000", row_at((await client.get("/daily")).text, str(TODAY)))

    async def test_old_pending_observation_is_told_until_acknowledged(self):
        old = "/edit/balance:1:2026-11-20"
        newest = "/edit/balance:1:2026-11-24"
        values = {"account_id": "1", "observed_on": "2026-11-20", "observed_yen": "1000"}
        async with self.client() as client:
            await self.save(client, "/edit/new", "plan", self.planned())
            await self.save(client, old, "adjust", values)
            blocked, _ = await self.save(client, "/edit/new", "plan",
                                         self.planned("2026-11-20", "100", account_id="1"), headers=HX)
            self.assertIn("再照合が必要", blocked.text)
            self.assertIn("観測日 2026-11-20", blocked.text)
            _, last_preview = await self.save(client, newest, "adjust", values | {
                "observed_on": str(TODAY), "observed_yen": "900",
            })
            self.assertIn("一致", last_preview.text)
            current = await client.get("/overview")
            self.assertIn("観測日 2026-11-20", current.text)
            allowed, _ = await self.save(client, old, "ack", values, headers=HX)
            self.assertEqual(self.database_value(
                "SELECT discrepancy_ack_yen FROM balance_adjustments WHERE on_date = '2026-11-20'"), -100)
            self.assertNotIn("再照合が必要", allowed.text)
            after, _ = await self.save(client, "/edit/2", "actual", {
                "actual_on": "2026-11-20", "actual_yen": "120",
            }, headers=HX)
            self.assertIn("以前の差 -100円 · 今の差 -120円", after.text)
            overview = (await client.get("/overview")).text
            self.assertIn("観測日 2026-11-20", overview)
            self.assertIn("観測日 2026-11-24", overview)

    async def test_opening_retains_history_and_updates_balances(self):
        with open_database(self.db, today=TODAY) as connection:
            connection.execute("UPDATE accounts SET opening_on = NULL, opening_yen = NULL WHERE id = 1")
            connection.execute("""INSERT INTO balance_adjustments (account_id, on_date, observed_yen, delta_yen)
                                  VALUES (1, '2026-11-22', 950, 350)""")
        async with self.client() as client:
            await self.save(client, "/edit/new", "plan", self.planned("2026-11-23", "200", account_id="1"))
            await self.save(client, "/edit/new", "plan", self.planned("2026-11-25", "25", account_id="1"))
            await self.save(client, "/edit/new", "plan", self.planned("2026-11-27", "200"))
            before = await client.get("/daily")
            self.assertIn("/edit/cell:balance:2026-11-24:1?", before.text)
            detail = await client.get("/edit/cell:balance:2026-11-24:1")
            self.assertIn("/edit/opening:1?", detail.text)
            response, preview = await self.save(client, "/edit/opening:1", "opening", {
                "account_id": "1", "observed_on": str(TODAY), "observed_yen": "750",
            })
            self.assertIn("2026-11-25 日初の期首残高 750円", editor(preview))
            self.assertIn("観測日までの行と調整は履歴に残り", editor(preview))
            after = await client.get(response.headers["location"])
            self.assertNotIn("/edit/opening:1?", after.text)
            self.assertIn("残高不明", row_at(after.text, "2026-11-22"))
            self.assertIn("残高不明", row_at(after.text, "2026-11-23"))
            self.assertIn("残高不明", row_at(after.text, "2026-11-24"))
            self.assertIn("725", row_at(after.text, "2026-11-25"))
            self.assertIn("下限割れ", row_at(after.text, "2026-11-27"))
            data = load_planner_data(self.db, today=TODAY)
            plan = calculate(data.accounts, data.flows, data.adjustments, today=TODAY,
                             display_start=TODAY, plan_end=data.plan_end)
            self.assertEqual(plan.living_funds[TODAY].status, "unknown")
            self.assertEqual(plan.living_funds[date(2026, 11, 25)].yen, 725)
            self.assertEqual(plan.living_funds[date(2026, 11, 27)].yen, 525)
            self.assertEqual(self.database_value("SELECT COUNT(*) FROM balance_adjustments"), 1)

    async def test_balance_validation_csrf_confirmation_and_concurrent_requests(self):
        values = {"account_id": "1", "observed_on": str(TODAY), "observed_yen": "-１０", "op": "adjust"}
        path = "/edit/balance"
        with open_database(self.db, today=TODAY) as connection:
            connection.execute("""UPDATE accounts
                                  SET active_to = '2026-11-23', opening_on = NULL, opening_yen = NULL
                                  WHERE id = 3""")
        async with self.client() as client:
            form = await self.form(client, path)
            for changes in ({"observed_on": "2026-11-25"}, {"observed_on": "2026-10-31"},
                            {"observed_yen": "1.2"}, {"observed_yen": "9223372036854775808"},
                            {"account_id": "3"}, {"account_id": "99"}):
                invalid = await client.post(path, data=form | values | changes, headers=ORIGIN)
                self.assertEqual(invalid.status_code, 422)
            _, payload = await self.preview(client, path, form | values)
            _, other = await self.preview(client, path, (await self.form(client, path)) | values)
            rejected = await client.post(path, data=payload, headers={"Origin": "http://example.invalid"})
            self.assertEqual(rejected.status_code, 403)
            self.assertEqual((await client.post(path, data=payload, headers={})).status_code, 403)
            self.assertEqual((await client.post(path, data=payload | {"observed_yen": "100"},
                                               headers=ORIGIN)).status_code, 409)
            first, duplicate = await asyncio.gather(
                client.post(path, data=payload, headers=ORIGIN),
                client.post(path, data=payload, headers=ORIGIN),
            )
            self.assertEqual((first.status_code, duplicate.status_code), (303, 303))
            independent = await client.post(path, data=other, headers=ORIGIN)
            self.assertEqual(independent.status_code, 409)
            self.assertEqual(self.database_value("SELECT revision FROM settings"), 1)
            self.assertEqual(self.database_value("SELECT observed_yen FROM balance_adjustments"), -10)
            for account, on in (("1", str(TODAY)), ("3", "2026-11-23")):
                opening = f"/edit/opening:{account}"
                invalid = await client.post(opening, headers=ORIGIN, data=(await self.form(client, opening)) | {
                    "account_id": account, "observed_on": on, "observed_yen": "100", "op": "opening",
                })
                self.assertEqual(invalid.status_code, 422)

    async def test_measure_10000_rows_reconciliation_save_and_partial_response(self):
        quiet(self)
        with open_database(self.db, today=TODAY) as connection:
            connection.execute("UPDATE settings SET plan_end_month = '2028-12'")
            first = date(2026, 11, 1)
            connection.executemany(
                """INSERT INTO flows (kind, item_id, account_id, forecast_on, forecast_yen)
                   VALUES ('income', 1, 1, ?, 100)""",
                [(str(first + timedelta(days=index * 790 // 10000)),) for index in range(10000)],
            )
            set_months(connection)
        path = "/edit/balance:1:2026-11-24?month=2026-11&span=all&days=all&account=1"
        timings = []
        opens = []
        async with self.client() as client:
            for amount in ("31000", "31001", "31002"):
                started = perf_counter()
                page = await client.get(path, headers=MODAL)
                opens.append(perf_counter() - started)
                self.assertEqual(page.headers["X-Planner-Editor"], "true")
                preview = await client.post(path, data=hidden_fields(page) | {
                    "account_id": "1", "observed_on": str(TODAY), "observed_yen": amount, "op": "adjust",
                }, headers=ORIGIN | MODAL)
                self.assertEqual(preview.status_code, 200)
                payload = hidden_fields(preview) | {"step": "save"}
                started = perf_counter()
                response = await client.post(path, data=payload, headers=ORIGIN | MODAL)
                timings.append(perf_counter() - started)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["X-Planner-Saved"], "true")
                self.assertIn('hx-swap-oob="true"', response.text)
                detail = await client.get("/edit/cell:balance:2026-11-24:1", headers=MODAL)
                self.assertIn("観測額 " + f"{int(amount):,}", detail.text)
        self.assertLessEqual(max(opens + timings), 1.0, (opens, timings))
        for label, values in (("open", opens), ("save and update", timings)):
            print(f"10,000 rows / modal {label}: " + ", ".join(f"{elapsed:.3f}s" for elapsed in values))

    def undo_baseline(self, *, today=TODAY):
        with open_database(self.db, today=today) as connection:
            contents = {}
            for table in ("accounts", "items", "flows", "balance_adjustments", "transfer_routes", "recurrences"):
                rows = connection.execute(f"SELECT * FROM {table} ORDER BY id")
                columns = [field[0] for field in rows.description]
                contents[table] = [{key: value for key, value in zip(columns, row) if key != "version"}
                                   for row in rows]
        data = load_planner_data(self.db, today=today)
        plan = calculate(data.accounts, data.flows, data.adjustments, today=today,
                         display_start=date(2026, 11, 1), plan_end=data.plan_end)
        waiting = pending(data, today, plan)
        return contents, plan, waiting, build_minimum_view(data, plan, today)

    async def undo_form(self, client):
        page = await client.get("/daily")
        self.assertEqual(page.status_code, 200)
        match = re.search(r'href="(/edit/undo/[^"]+)"[^>]*>取り消す', page.text)
        self.assertIsNotNone(match)
        path = unescape(match[1])
        preview = await client.get(path)
        self.assertEqual(preview.status_code, 200, preview.text[:350])
        self.assertIn("確認して取り消す", preview.text)
        return path, preview, hidden_fields(preview)

    async def test_undo_every_editor_operation_and_group(self):
        with open_database(self.db, today=TODAY) as connection:
            connection.execute("UPDATE accounts SET opening_on = NULL, opening_yen = NULL WHERE id = 2")
        balance = {"account_id": "1", "observed_on": str(TODAY), "observed_yen": "900"}
        transfer = {"kind": "transfer", "forecast_on": str(TODAY), "forecast_yen": "95",
                    "account_id": "1", "to_account_id": "2", "memo": ""}
        expense = self.planned(str(TODAY), account_id="1")
        actual = {"actual_on": str(TODAY), "actual_yen": "40"}

        async with self.client() as client:
            async def check(path, op, values, *, count=1, reconciliation=False, headers=None):
                before = self.undo_baseline()
                save, _ = await self.save(client, path, op, values, headers=headers)
                if headers:
                    self.assertIn('id="last-edit"', save.text)
                    links = re.findall(r'href="(/edit/undo/[^"]+)"', save.text)
                    self.assertEqual((len(links), len(set(links))), (2, 1))
                self.assertIn("↶ 元に戻す：", (await client.get("/")).text)
                undo, preview, form = await self.undo_form(client)
                self.assertIn(f"· {count}件", preview.text)
                if reconciliation:
                    self.assertIn("「再照合が必要」の変化", preview.text)
                self.assertNotEqual(self.undo_baseline(), before)
                response = await client.post(undo, data=form, headers=ORIGIN)
                self.assertEqual(response.status_code, 303, response.text[:350])
                after = await client.get(response.headers["location"])
                self.assertEqual(after.status_code, 200)
                self.assertNotIn('>取り消す</a>', after.text)
                self.assertIn("↶ 元に戻す（戻せる操作はありません）", after.text)
                self.assertEqual(self.undo_baseline(), before)

            await check("/edit/new", "plan", expense, headers=HX)
            await check("/edit/new", "actual", expense)
            await check("/edit/transfer", "plan", transfer)
            await check("/edit/item", "item", {"name": "架空の項目", "kind": "income"})
            await check("/edit/opening:2", "opening", balance | {"account_id": "2"})
            await check("/edit/balance", "adjust", balance)
            await check("/edit/balance", "ack", balance)

            await self.save(client, "/edit/new", "plan", expense)
            await self.save(client, "/edit/new", "plan", expense)
            one, two = (f"/edit/{flow.id}" for flow in self.flows())
            await check(one, "plan", expense | {"forecast_yen": "60", "forecast_on": "2026-11-26"})
            await check(one, "exclude", {})
            await check(one, "actual", actual)
            await check(one, "as_planned", {})
            await check(one, "none", {"actual_on": str(TODAY)})
            rows = load_planner_data(self.db, today=TODAY).flow_metadata
            await check("/edit/bulk", "bulk",
                        {"selected": [f"{id_}:{version}" for id_, (version, _) in rows.items()]}, count=2)
            await self.save(client, one, "exclude")
            await check(one, "restore", {})
            await self.save(client, one, "restore")
            await self.save(client, one, "as_planned")
            await check(one, "clear", {})
            await check(one, "actual", actual)
            await self.save(client, "/edit/balance", "adjust", balance)
            await check(two, "actual", actual, reconciliation=True)
            adjustment_version = self.database_value("SELECT version FROM balance_adjustments")
            await check("/edit/balance", "cancel_adjustment", balance)
            self.assertEqual(self.database_value("SELECT version FROM balance_adjustments"),
                             adjustment_version + 1)
            await check("/edit/balance", "adjust", balance | {"observed_yen": "1000"})
            await check("/edit/balance", "ack", balance | {"observed_yen": "1000"})

    async def test_undo_confirmation_csrf_replay_and_old_forms(self):
        async with self.client() as client:
            await self.save(client, "/edit/new", "plan", self.planned())
            old = await self.form(client, "/edit/1")
            _, saved_form = await self.preview(client, "/edit/1", old | self.planned(memo="<img src=x>") | {"op": "plan"})
            await client.post("/edit/1", data=saved_form, headers=ORIGIN)
            _, stale_tab = await self.preview(client, "/edit/1", (await self.form(client, "/edit/1")) |
                                              self.planned(amount="80") | {"op": "plan"})
            path, preview, form = await self.undo_form(client)
            self.assertIn("&lt;img src=x&gt;", preview.text)
            self.assertNotIn("<img src=x>", preview.text)
            self.assertNotIn("<script", preview.text)
            _, _, second_form = await self.undo_form(client)
            for headers in ({}, {"Origin": "null", "Referer": BASE_URL + "/"},
                            {"Origin": "http://example.invalid"},
                            [("Origin", BASE_URL), ("Origin", BASE_URL)]):
                self.assertEqual((await client.post(path, data=form, headers=headers)).status_code, 403)
            self.assertEqual((await client.post(path, data=form,
                                                headers=ORIGIN | {"Host": "invalid.test"})).status_code, 400)
            self.assertEqual((await client.post(path, data=form | {"confirmed": "0" * 64},
                                                headers=ORIGIN)).status_code, 409)
            responses = await asyncio.gather(*(client.post(path, data=form, headers=ORIGIN) for _ in range(2)))
            self.assertEqual([response.status_code for response in responses], [303, 303])
            self.assertEqual((await client.post(path, data=second_form, headers=ORIGIN)).status_code, 409)
            self.assertEqual((await client.post("/edit/1", data=old | self.planned() | {"op": "plan"},
                                                headers=ORIGIN)).status_code, 409)
            self.assertEqual((await client.post("/edit/1", data=stale_tab, headers=ORIGIN)).status_code, 409)
            self.assertEqual(self.database_value("SELECT version FROM flows"), 3)
            self.assertEqual(self.database_value("SELECT revision FROM settings"), 3)
            self.assertEqual(self.database_value("SELECT COUNT(*) FROM operation_receipts"), 3)
            self.assertEqual((await client.post("/edit/1", data=saved_form, headers=ORIGIN)).status_code, 303)
            self.assertEqual(self.database_value("SELECT revision FROM settings"), 3)
            self.assertIsNone(load_planner_data(self.db, today=TODAY).flow_metadata[1][1] or None)

    async def test_undo_refuses_later_save_and_direct_database_changes(self):
        async with self.client() as client:
            await self.save(client, "/edit/new", "plan", self.planned())
            stale, _, stale_form = await self.undo_form(client)
            await self.save(client, "/edit/new", "plan", self.planned())
            self.assertEqual((await client.get(stale)).status_code, 409)
            self.assertEqual((await client.post(stale, data=stale_form, headers=ORIGIN)).status_code, 409)
            for mutation, reset in (
                ("UPDATE accounts SET name = '変更' WHERE id = 2",
                 "UPDATE accounts SET name = '口座B' WHERE id = 2"),
                ("UPDATE items SET active_to = '2027-01-01' WHERE id = 2",
                 "UPDATE items SET active_to = NULL WHERE id = 2"),
                ("UPDATE flows SET version = version + 1 WHERE id = 2",
                 "UPDATE flows SET version = version - 1 WHERE id = 2"),
                ("UPDATE flows SET memo = '変更' WHERE id = 1",
                 "UPDATE flows SET memo = '' WHERE id = 1"),
                ("UPDATE settings SET revision = revision + 1",
                 "UPDATE settings SET revision = revision - 1"),
            ):
                with self.subTest(mutation=mutation):
                    path, _, form = await self.undo_form(client)
                    with open_database(self.db, today=TODAY) as connection:
                        connection.execute(mutation)
                    baseline = self.db.read_bytes()
                    self.assertNotIn('>取り消す</a>', (await client.get("/daily")).text)
                    for result in (await client.get(path), await client.post(path, data=form, headers=ORIGIN)):
                        self.assertEqual(result.status_code, 409)
                        self.assertIn("変わ", result.text)
                    self.assertEqual(self.db.read_bytes(), baseline)
                    with open_database(self.db, today=TODAY) as connection:
                        connection.execute(reset)

    async def test_undo_business_day_change_and_atomic_rejection(self):
        async with self.client() as client:
            await self.save(client, "/edit/new", "actual", self.planned(str(TODAY), account_id="1"))
            await self.save(client, "/edit/new", "plan", self.planned(str(TODAY), account_id="1"))
            operation = save_operation("row-clear", [
                Change("flows", {"actual_state": "pending", "actual_on": None, "actual_yen": None}, 1, 1),
                Change("flows", {"memo": "架空のメモ"}, 2, 1),
            ], path=self.db, today=TODAY)
            path = f"/edit/undo/{operation.revision}"

        earlier = TODAY - timedelta(days=1)
        async with self.client(create_app(self.db, today=earlier)) as client:
            self.assertIn('>取り消す</a>', (await client.get("/daily")).text)
            rejected = await client.get(path)
            self.assertEqual(rejected.status_code, 422)
            self.assertIn(f"保存時の業務日 {TODAY} → 現在の業務日 {earlier}", rejected.text)
            self.assertIn("現在の業務日より後", rejected.text)

        baseline = self.db.read_bytes()
        with self.assertRaisesRegex(UndoUnavailable, "現在の業務日より後"):
            undo_operation(path=self.db, request_key="fictional", expected_day=earlier,
                           expected_revision=operation.revision, today=earlier)
        self.assertEqual(self.db.read_bytes(), baseline)

        later = TODAY + timedelta(days=1)
        async with self.client(create_app(self.db, today=later)) as client:
            path, preview, form = await self.undo_form(client)
            self.assertIn(f"保存時の業務日 {TODAY} → 現在の業務日 {later}", preview.text)
            self.assertEqual((await client.post(path, data=form, headers=ORIGIN)).status_code, 303)
        first, second = self.flows()
        self.assertEqual((first.actual_on, first.actual_state), (TODAY, "confirmed"))
        self.assertEqual(load_planner_data(self.db, today=TODAY).flow_metadata[second.id], (3, ""))

    async def test_undo_of_new_transfer_restores_everything_and_rejects_deleted_row_form(self):
        selection = "?month=2026-11&days=all&span=6&account=2"
        async with self.client() as client:
            await self.save(client, "/edit/new", "plan", self.planned("2026-11-27", "130"))
            before = self.undo_baseline()
            save, _ = await self.save(client, "/edit/transfer" + selection, "plan", self.planned(
                "2026-11-26", "100", kind="transfer", account_id="1", to_account_id="2"), headers=HX)
            self.assertNotEqual(self.undo_baseline(), before)
            form = await self.form(client, "/edit/2")
            match = re.search(r'href="(/edit/undo/[^"]+)"[^>]*>取り消す', save.text)
            self.assertIsNotNone(match)
            path = unescape(match[1])
            confirmation = await client.get(path)
            result = await client.post(path, data=hidden_fields(confirmation), headers=ORIGIN)
            self.assertEqual(result.status_code, 303)
            latest = await client.get(result.headers["location"])
            self.assertIn('span=6', result.headers["location"])
            self.assertIn('account=2', result.headers["location"])
            self.assertIn('aria-current="page">日ごと', latest.text)
            self.assertIn("-130", row_at(latest.text, "2026-11-27"))
            self.assertNotIn("/edit/2?", latest.text)
            self.assertEqual(self.undo_baseline(), before)
            stale = await client.post("/edit/2", data=form | self.planned() | {"op": "plan"}, headers=ORIGIN)
            self.assertEqual(stale.status_code, 409)

    async def test_undo_confirmation_expires_when_business_day_changes(self):
        day = TODAY

        class Instant:
            def date(self):
                return day

        with patch("planner.web.datetime") as clock, patch("planner.store.business_day", lambda: day):
            clock.now.return_value = Instant()
            async with self.client(create_app(self.db)) as client:
                await self.save(client, "/edit/new", "plan", self.planned())
                path, _, form = await self.undo_form(client)
                day += timedelta(days=1)
                result = await client.post(path, data=form, headers=ORIGIN)
                self.assertEqual(result.status_code, 409)
                self.assertIn(f"{TODAY} → {day}", result.text)
                self.assertEqual(self.database_value("SELECT revision FROM settings"), 1)
                path, confirmation, form = await self.undo_form(client)
                self.assertIn(f"保存時の業務日 {TODAY} → 現在の業務日 {day}", confirmation.text)
                self.assertEqual((await client.post(path, data=form, headers=ORIGIN)).status_code, 303)

    async def test_undo_unavailable_for_unknown_operation_and_preexisting_history(self):
        async with self.client() as client:
            await self.save(client, "/edit/new", "plan", self.planned())
            path, _, _ = await self.undo_form(client)
            with open_database(self.db, today=TODAY) as connection:
                operation, payload = connection.execute("SELECT operation, before_payload FROM last_edit").fetchone()
                old_payload = json.loads(payload)
                del old_payload["after_digest"]
                del old_payload["saved_at"]
                connection.execute("UPDATE last_edit SET before_payload = ?", (json.dumps(old_payload),))
            page = await client.get("/daily")
            self.assertNotIn('>取り消す</a>', page.text)
            self.assertIn("取消導入前", page.text)
            self.assertEqual((await client.get(path)).status_code, 422)
            with open_database(self.db, today=TODAY) as connection:
                connection.execute("UPDATE last_edit SET operation = 'unknown_operation', before_payload = ?", (payload,))
            self.assertNotIn('>取り消す</a>', (await client.get("/daily")).text)
            self.assertEqual((await client.get(path)).status_code, 422)
            with open_database(self.db, today=TODAY) as connection:
                connection.execute("UPDATE last_edit SET operation = ?", (operation,))
            await self.undo_form(client)

    async def test_seed_force_expires_unsubmitted_forms_partial_reads_and_receipt_replays(self):
        self.db = self.db.with_name("seed.sqlite")
        seed_database(self.db, today=TODAY)
        self.app = create_app(self.db, today=TODAY)
        selection = "?month=2026-11&account=2&span=6&days=all"
        row = "/edit/1" + selection
        new = "/edit/new" + selection
        changed = self.planned(str(TODAY), "75", account_id="1", item_id="8", memo="作り直し前")
        async with self.client() as client:
            first = await client.get("/overview" + selection)
            initial_snapshot = first.headers["X-Planner-Snapshot"]
            _, old_edit = await self.preview(client, row, (await self.form(client, row)) |
                                             changed | {"op": "clear"})
            _, unsubmitted = await self.preview(client, new, (await self.form(client, new)) |
                                                changed | {"op": "plan"})
            _, received = await self.preview(client, new, (await self.form(client, new)) |
                                             changed | {"op": "plan"})
            self.assertEqual((await client.post(new, data=received, headers=ORIGIN)).status_code, 303)
            seed_database(self.db, today=TODAY, force=True)
            self.assertEqual(self.database_value("SELECT COUNT(*) FROM operation_receipts"), 0)
            self.assertEqual(self.database_value("SELECT revision FROM settings"), 2)
            self.assertEqual(self.database_value("SELECT version FROM flows WHERE id = 1"), 1)
            baseline = self.db.read_bytes()
            for path, payload in ((row, old_edit), (new, unsubmitted), (new, received)):
                response = await client.post(path, data=payload, headers=ORIGIN)
                self.assertEqual(response.status_code, 409)
                self.assertIn("画面全体を再読み込み", response.text)
                self.assertNotIn('>取り消す</a>', response.text)
            for path in ("/parts/chart", "/parts/daily", "/parts/month", "/edit/1"):
                former = await client.get(path + selection, headers=HX | {"X-Planner-Snapshot": initial_snapshot})
                self.assertEqual(former.status_code, 409)
                self.assertEqual(former.headers["X-Planner-Snapshot"], f"{TODAY}:2")
            stale_editor = await client.get(row, headers=HX | {"X-Planner-Snapshot": initial_snapshot})
            self.assertIn("画面全体を再読み込み", editor(stale_editor))
            self.assertIn("account=2", stale_editor.headers["X-Planner-Selection"])
            self.assertIn("span=6", stale_editor.headers["X-Planner-Selection"])
            self.assertIn("days=all", stale_editor.headers["X-Planner-Selection"])
            self.assertEqual(self.db.read_bytes(), baseline)
            seed_database(self.db, today=TODAY, force=True)
            self.assertEqual(self.database_value("SELECT revision FROM settings"), 3)

    async def test_zero_observation_difference_resolves_with_and_without_acknowledgement(self):
        async with self.client() as client:
            await self.save(client, "/edit/new", "plan", self.planned("2026-11-20", "100", account_id="1"))
            await self.save(client, "/edit/new", "plan", self.planned())
            for previous in (-100, None):
                with self.subTest(previous=previous):
                    with open_database(self.db, today=TODAY) as connection:
                        connection.execute("DELETE FROM balance_adjustments")
                        connection.execute(
                            """INSERT INTO balance_adjustments
                               (account_id, on_date, observed_yen, delta_yen, discrepancy_ack_yen)
                               VALUES (1, ?, 1000, 0, ?)""", (str(TODAY), previous),
                        )
                    before = await client.get("/overview")
                    self.assertEqual("再照合が必要" in before.text, previous is None)
                    saved, preview = await self.save(
                        client, "/edit/new", "plan",
                        self.planned("2026-11-21", "100", account_id="1", item_id="1", kind="income"),
                        headers=HX,
                    )
                    self.assertNotIn("再照合が必要", editor(preview))
                    self.assertNotIn("再照合が必要", saved.text)
                    detail = await client.get("/edit/cell:balance:2026-11-24:1")
                    self.assertIn("観測差 0円", detail.text)
                    path, reversal, form = await self.undo_form(client)
                    if previous is None:
                        self.assertIn("一致", reversal.text)
                        self.assertIn("再照合が必要", reversal.text)
                    self.assertEqual((await client.post(path, data=form, headers=ORIGIN)).status_code, 303)
                    after = await client.get("/overview")
                    self.assertEqual("再照合が必要" in after.text, previous is None)

    async def test_readme_seed_opening_workflow_and_kind_specific_fields(self):
        self.db = self.db.with_name("seed.sqlite")
        seed_database(self.db, today=TODAY)
        self.app = create_app(self.db, today=TODAY)
        async with self.client() as client:
            page = await client.get("/daily?days=all")
            self.assertIn("期首未設定の口座<br>日末残高", page.text)
            self.assertIn("/edit/cell:balance:2026-11-24:5?", page.text)
            detail = await client.get("/edit/cell:balance:2026-11-24:5")
            self.assertIn("/edit/opening:5?", detail.text)
            history = self.database_value("SELECT COUNT(*) FROM flows WHERE account_id = 5")
            self.assertEqual(history, 2)
            result, preview = await self.save(client, "/edit/opening:5?days=all", "opening", {
                "account_id": "5", "observed_on": str(TODAY), "observed_yen": "12000",
            })
            self.assertIn("2026-11-25 日初の期首残高 12,000円", preview.text)
            after = await client.get(result.headers["location"])
            self.assertNotIn("/edit/opening:5?", after.text)
            self.assertIn("残高不明", row_at(after.text, str(TODAY)))
            self.assertIn("12,000", row_at(after.text, "2026-11-25"))
            self.assertEqual(self.database_value("SELECT COUNT(*) FROM flows WHERE account_id = 5"), history)
            regular = editor(await client.get("/edit/new"))
            transfer = editor(await client.get("/edit/transfer"))
            self.assertIn('data-flow-field="destination" hidden', regular)
            self.assertIn('name="to_account_id" disabled', regular)
            self.assertIn('data-flow-field="item" hidden', transfer)
            self.assertIn('name="item_id" disabled', transfer)
            self.assertIn("予定を動かすときは", regular)
            self.assertIn("実際に発生した日と金額を記録する", regular)

    async def test_full_page_reads_undo_summary_without_simulating_reversal(self):
        async with self.client() as client:
            await self.save(client, "/edit/new", "plan", self.planned())
            with patch("planner.store._review_reversal", side_effect=AssertionError) as review:
                page = await client.get("/daily")
                self.assertEqual(page.status_code, 200)
                self.assertIn("直前の保存 · 予定の登録", page.text)
                self.assertIn("· 1件", page.text)
                review.assert_not_called()
            await self.undo_form(client)

    async def test_measure_10000_row_bulk_undo(self):
        quiet(self)
        with open_database(self.db, today=TODAY) as connection:
            connection.executemany(
                """INSERT INTO flows (kind, item_id, account_id, forecast_on, forecast_yen)
                   VALUES ('income', 1, 1, ?, 100)""", [(str(TODAY),)] * 10_000,
            )
            set_months(connection)
        before = self.undo_baseline()
        values = {"actual_state": "confirmed", "actual_on": TODAY, "actual_yen": 100}
        started = perf_counter()
        saved = save_operation("row-bulk", [Change("flows", values, i, 1) for i in range(1, 10_001)],
                               path=self.db, today=TODAY)
        save_seconds = perf_counter() - started
        path = f"/edit/undo/{saved.revision}"
        async with self.client() as client:
            started = perf_counter()
            page = await client.get("/daily")
            full_seconds = perf_counter() - started
            self.assertEqual(page.status_code, 200)
            self.assertIn("· 10000件", page.text)
            started = perf_counter()
            preview = await client.get(path)
            preview_seconds = perf_counter() - started
            self.assertEqual(preview.status_code, 200)
            self.assertIn("· 10000件", preview.text)
            form = hidden_fields(preview)
            started = perf_counter()
            result = await client.post(path, data=form, headers=ORIGIN)
            undo_seconds = perf_counter() - started
            self.assertEqual(result.status_code, 303)
        self.assertEqual(self.database_value("SELECT COUNT(*) FROM flows WHERE version = 3"), 10_000)
        self.assertEqual(self.undo_baseline(), before)
        print(f"10,000 rows / bulk save {save_seconds:.3f}s, full GET {full_seconds:.3f}s, "
              f"undo GET {preview_seconds:.3f}s, POST {undo_seconds:.3f}s")
