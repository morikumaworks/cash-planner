"""Exercise stage 3 through the web and check its calculation boundaries."""

import csv
import io
import re
import unittest
from dataclasses import replace
from datetime import date
from html import unescape
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from zipfile import ZipFile

import httpx

from tests.planner.flow_fixture import set_months
from planner import calculate
from planner.db import open_database
from planner.export import write_archive
from planner.loading import Subscription, load_planner_data
from planner.seed import seed_database
from planner.variance import monthly_variance
from planner.web import create_app
from planner.web_subscriptions import list_context, next_renewal
from tests.planner.test_web import BASE_URL, TODAY
from tests.planner.test_web_edit import MODAL, ORIGIN, hidden_fields


class Stage3Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory())) / "fictional.sqlite"
        seed_database(self.db, today=TODAY)
        self.app = create_app(self.db, today=TODAY)

    def client(self):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url=BASE_URL)

    def data(self):
        return load_planner_data(self.db, today=TODAY)

    async def edit(self, client, path, fields, *, modal=False, expected=303):
        headers = MODAL if modal else {}
        editor = await client.get(path, headers=headers)
        self.assertEqual(editor.status_code, 200)
        form = hidden_fields(editor) | fields
        self.assertEqual((await client.post(path, data=form, headers=headers)).status_code, 403)
        review = await client.post(path, data=form, headers=headers | ORIGIN)
        self.assertEqual(review.status_code, 200)
        confirmed = hidden_fields(review)
        self.assertIn("confirmed", confirmed)
        payload = confirmed | {"step": "save"}
        reply = await client.post(path, data=payload, headers=headers | ORIGIN)
        self.assertEqual(reply.status_code, expected)
        revision = self.data().revision
        retry = await client.post(path, data=payload, headers=headers | ORIGIN)
        self.assertEqual(retry.status_code, expected)
        self.assertEqual(self.data().revision, revision)

    async def undo(self, client, view):
        path = f"/edit/undo/{self.data().revision}?view={view}"
        preview = await client.get(path)
        self.assertEqual(preview.status_code, 200)
        self.assertEqual((await client.post(path, data=hidden_fields(preview), headers=ORIGIN)).status_code, 303)

    def test_renewal_intervals_and_totals(self):
        sub = Subscription(10, "架空", "", 30, date(2024, 2, 29), "yearly", "", 4,
                           date(2024, 1, 1), None, 1)
        self.assertEqual(next_renewal(sub, date(2026, 2, 28)), date(2026, 2, 28))  # Saturday
        self.assertEqual(next_renewal(sub, date(2027, 3, 1)), date(2028, 2, 29))
        self.assertIsNone(next_renewal(replace(sub, active_to=date(2028, 2, 28)), date(2027, 3, 1)))
        monthly = replace(sub, id=11, cadence="monthly", renewal_anchor=date(2024, 1, 31),
                          active_from=date(2026, 11, 1), active_to=TODAY, amount_yen=40)
        self.assertEqual(next_renewal(replace(monthly, active_to=None), TODAY), date(2026, 11, 30))
        future = replace(monthly, id=12, active_from=date(2026, 12, 1), active_to=None, amount_yen=500)
        self.assertEqual(next_renewal(future, TODAY), date(2026, 12, 31))
        data = replace(self.data(), subscriptions={10: sub, 11: monthly, 12: future}, billing=())
        totals = list_context(data, TODAY)
        self.assertEqual(totals["subscription_totals"], {"yearly": 30, "monthly": 40})
        self.assertEqual(totals["annualized"], 510)
        self.assertIsNone(totals["subscription_groups"]["monthly"][0][1])

    async def test_order_updates_settings_month_chart_csv_and_undo(self):
        original = self.data()
        path = "/edit/account-order/2/up"
        async with self.client() as client:
            settings = await client.get("/settings")
            pattern = rf'<form method="post" action="{path}[^"]*">(.*?)</form>'
            form = dict(re.findall(r'name="([^"]+)" value="([^"]*)"', re.search(pattern, settings.text, re.S)[1]))
            self.assertEqual((await client.post(path, data=form)).status_code, 403)
            self.assertEqual((await client.post(path, data=form, headers=ORIGIN)).status_code, 303)
            self.assertEqual((await client.post(path, data=form, headers=ORIGIN)).status_code, 303)
            self.assertEqual((await client.post(path, data=form | {"key": uuid4().hex},
                                                headers=ORIGIN)).status_code, 409)
            ordered = self.data()
            self.assertEqual(tuple(ordered.account_names), (2, 1, 3, 4, 5))
            for url, start, end in [
                ("/settings", 'id="accounts-heading"', "</tbody>"),
                ("/daily", 'id="daily-table"', "</thead>"),
                ("/overview", 'aria-label="口座"', "</nav>"),
            ]:
                with self.subTest(url=url):
                    response = await client.get(url)
                    fragment = response.text.split(start, 1)[1].split(end, 1)[0]
                    self.assertLess(fragment.index("貯蓄"), fragment.index("普通"))
            stream = io.BytesIO()
            write_archive(self.db, stream)
            with ZipFile(stream) as archive:
                accounts = list(csv.DictReader(io.StringIO(archive.read("accounts.csv").decode())))
                self.assertEqual([row["id"] for row in accounts[:2]], ["2", "1"])
            await self.undo(client, "settings")
            self.assertEqual(tuple(self.data().account_names), tuple(original.account_names))

    async def test_billing_edit_expiry_and_plan_invariance(self):
        original = self.data()
        kwargs = dict(today=TODAY, display_start=TODAY, plan_end=original.plan_end)

        def effects(data):
            return tuple(calculate(data.accounts, data.flows, data.adjustments, **kwargs).cells.items())

        flow = next(flow for flow in original.flows if flow.actual_state == "none")
        with open_database(self.db) as connection:
            connection.execute("UPDATE flows SET item_id = 4 WHERE id = ?", (flow.id,))
        original = self.data()
        before = effects(original)
        fields = dict(name="架空の新契約", amount_yen="99000", renewal_anchor=str(TODAY),
                      cadence="monthly", card_item_id="4", active_from=str(TODAY),
                      purpose="架空の用途", usage_frequency="毎日", active_to="")
        async with self.client() as client:
            await self.edit(client, "/edit/subscription/new/new", fields, modal=True, expected=200)
            page = await client.get("/subscriptions")
            self.assertIn("未対応", page.text)
            self.assertIn("年換算", page.text)
            new_id = max(self.data().subscriptions)
            path = f"/edit/subscription/billing/{new_id}"
            option_page = await client.get(path)
            self.assertIn(f'value="{flow.id}"', option_page.text)
            wrong_card = next(f for f in original.flows if original.flow_item_ids.get(f.id) == 5)
            self.assertNotIn(f'<option value="{wrong_card.id}"', option_page.text)
            form = hidden_fields(option_page) | {"renewal_on": str(TODAY), "flow_id": str(wrong_card.id)}
            self.assertEqual((await client.post(path, data=form, headers=ORIGIN)).status_code, 422)
            stale = hidden_fields(option_page) | {"renewal_on": str(TODAY), "flow_id": str(flow.id)}
            await self.edit(client, path, {"renewal_on": str(TODAY), "flow_id": str(flow.id)})
            self.assertEqual((await client.post(path, data=stale, headers=ORIGIN)).status_code, 409)
            detail = await client.get(f"/edit/{flow.id}", headers=MODAL)
            self.assertIn("引落額 0円", detail.text)
            self.assertIn("内訳の方が多い", detail.text)
            day_detail = await client.get(f"/edit/cell:expense:{flow.actual_on}", headers=MODAL)
            self.assertIn("内訳合計 99,000円", day_detail.text)
            self.assertIn("内訳の方が多い", (await client.get("/subscriptions")).text)
            self.assertEqual(effects(self.data()), before)

            edit_path = f"/edit/subscription/edit/{new_id}"
            await self.edit(client, edit_path, fields | {"amount_yen": "300"})
            self.assertEqual(next(row.amount_yen for row in self.data().billing if row.subscription_id == new_id), 99000)
            self.assertEqual(effects(self.data()), before)
            await self.undo(client, "subscriptions")
            self.assertEqual(self.data().subscriptions[new_id].amount_yen, 99000)
            fixed = f"{path}/{TODAY}"
            await self.edit(client, fixed, {"flow_id": ""})
            self.assertFalse(any(row.subscription_id == new_id for row in self.data().billing))
            await self.undo(client, "subscriptions")
            self.assertTrue(any(row.subscription_id == new_id for row in self.data().billing))
            await self.edit(client, f"/edit/subscription/end/{new_id}", {"active_to": str(TODAY)})
            self.assertEqual(self.data().subscriptions[new_id].active_to, TODAY)
            self.assertEqual(effects(self.data()), before)
            await self.undo(client, "subscriptions")
            self.assertIsNone(self.data().subscriptions[new_id].active_to)

    async def test_variance_months_none_transfer_and_links(self):
        with open_database(self.db) as db:
            db.execute("DELETE FROM subscription_billing")
            db.execute("DELETE FROM flows")
            db.executemany(
                """INSERT INTO flows (kind, item_id, account_id, to_account_id, forecast_on, forecast_yen,
                                      actual_state, actual_on, actual_yen)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    ("expense", 4, 1, None, "2026-10-31", 100, "confirmed", "2026-11-02", 90),
                    ("expense", 4, 1, None, "2026-11-02", 50, "none", "2026-11-02", 0),
                    ("expense", 4, 1, None, "2026-11-02", 1000, "pending", None, None),
                    ("transfer", None, 1, 2, "2026-11-02", 70, "confirmed", "2026-11-02", 60),
                ],
            )
            set_months(db)
            db.execute("UPDATE flows SET month='2026-10' WHERE forecast_yen=100")
        data = self.data()
        buckets = monthly_variance(data)
        october = buckets[date(2026, 10, 1)]
        november = buckets[date(2026, 11, 1)]
        self.assertEqual(october[0][1:4], (100, 90, -10))
        self.assertEqual(november[0][1:4], (50, 0, -50))
        self.assertEqual(november[1][:4], ("普通 → 貯蓄", 70, 60, -10))
        self.assertFalse(november[0][4])
        id_ = next(iter(october[0][4]))
        async with self.client() as client:
            response = await client.get("/overview")
            self.assertIn("現在保存されている予測値", response.text)
            self.assertIn("2026年10月", response.text)
            self.assertIn("2026年11月", response.text)
            links = re.findall(rf'href="(/edit/{id_}\?[^"]+)"', response.text)
            self.assertEqual(len(links), 1)
            self.assertIn("実績 2026-11-02 90円", (await client.get(unescape(links[0]))).text)
