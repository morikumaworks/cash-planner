import json
import sqlite3
import unittest
from contextlib import closing
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from planner import backup
from planner.db import DatabaseError
from planner.seed import seed_database
from planner.store import Change, save_operation, undo_operation
from planner.web import create_app


DAY = date(2026, 11, 24)


class HistoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "fictional.sqlite"
        seed_database(self.path, today=DAY)

    def history(self, path=None):
        with closing(sqlite3.connect(path or self.path)) as db:
            return db.execute("SELECT * FROM edit_history ORDER BY id").fetchall()

    def row(self, table):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return dict(db.execute(f"SELECT * FROM {table} WHERE id=1").fetchone())

    def test_save_and_undo(self):
        for index, (operation, table, field, value) in enumerate([
            ("row-plan", "flows", "forecast_yen", 123),
            ("row-actual", "flows", "actual_yen", 321),
            ("balance-adjust", "balance_adjustments", "observed_yen", 500),
            ("recurrence-revise", "recurrences", "amount_yen", 600),
            ("master-item", "items", "name", "架空項目"),
            ("master-account", "accounts", "name", "架空口座"),
            ("subscription-edit", "subscriptions", "purpose", "架空用途"),
            ("transfer-settings", "transfer_routes", "lead_days", 3),
            ("transfer-settings", "settings", "round_unit_yen", 500),
        ]):
            with self.subTest(operation=operation, table=table):
                before = self.row(table)
                version = before.get("version", index * 2)
                change = Change(table, {field: value}, 1, version)
                for undo in (False, True):
                    revision = index * 2 + int(undo)
                    for _ in range(2):
                        options = dict(path=self.path, today=DAY, expected_day=DAY,
                                       request_key=f"test-{revision}", expected_revision=revision)
                        if undo:
                            undo_operation(**options)
                        else:
                            save_operation(operation, [change], **options)
                    after = self.row(table)
                    records = self.history()
                    self.assertEqual(len(records), revision + 1)
                    _, stamp, name, day, saved, payload = records[-1]
                    self.assertTrue(stamp.endswith("+09:00"))
                    self.assertEqual((name, day, saved),
                                     ("undo" if undo else operation, DAY.isoformat(), revision + 1))
                    self.assertEqual(json.loads(payload)["rows"], [
                        dict(table=table, id=1, before=before, after=after)])
                    before = after

    def test_transfer_confirm_and_undo(self):
        changes = [Change("flows", dict(kind="transfer", account_id=2, to_account_id=1,
                                        forecast_on=DAY, forecast_yen=value, origin="proposal"))
                   for value in (100, 200)]
        save_operation("transfer-confirm", changes, path=self.path, today=DAY)
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            transfers = [dict(row) for row in db.execute(
                "SELECT * FROM flows WHERE origin='proposal' ORDER BY id")]
        self.assertEqual(len(transfers), 2)
        undo_operation(path=self.path, today=DAY, expected_day=DAY,
                       expected_revision=1, request_key="undo")
        saved, undone = self.history()
        for record, undo in [(saved, False), (undone, True)]:
            self.assertEqual(json.loads(record[-1])["rows"], [
                dict(table="flows", id=row["id"], before=row if undo else None,
                     after=None if undo else row) for row in transfers])

    def test_atomic_append_and_restore(self):
        change = Change("accounts", {"name": "架空"}, 1, 1)
        before = self.path.read_bytes()
        with patch("planner.store.append_history", side_effect=sqlite3.OperationalError()), (
            self.assertRaises(DatabaseError)
        ):
            save_operation("master-account", [change], path=self.path, today=DAY)
        self.assertEqual(before, self.path.read_bytes())
        save_operation("master-account", [change], path=self.path, today=DAY)
        with closing(sqlite3.connect(self.path)) as db:
            for sql in ("UPDATE edit_history SET revision=0", "DELETE FROM edit_history",
                        "INSERT OR REPLACE INTO edit_history SELECT * FROM edit_history"):
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute(sql)
        restored = self.path.with_name("restored.sqlite")
        backup.restore(backup.create(self.path, day=DAY).path, restored, day=DAY)
        self.assertEqual(self.history(restored), self.history())

    async def test_view(self):
        name = "<b>架空&口座</b>"
        save_operation("master-account", [Change("accounts", dict(
            name=name, code="extra", planning=0, active_from=DAY), None, None)], path=self.path, today=DAY)
        undo_operation(path=self.path, today=DAY, expected_day=DAY,
                       expected_revision=1, request_key="undo")
        for i in range(49):
            save_operation("row-plan", [Change("flows", {"forecast_yen": i + 1}, 1, i + 1)],
                           path=self.path, today=DAY)
        before = self.path.read_bytes()
        app = create_app(self.path, today=DAY)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://127.0.0.1:8896") as client:
            for page, count in [(1, 50), (2, 1)]:
                response = await client.get(f"/history?page={page}")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.text.count("<h2>"), count)
                self.assertIn("&lt;b&gt;架空&amp;口座&lt;/b&gt;", response.text)
                self.assertNotIn("<button", response.text)
                self.assertNotIn("forecast_yen", response.text)
        self.assertEqual(before, self.path.read_bytes())
