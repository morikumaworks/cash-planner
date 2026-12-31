"""Going back to a backup either replaces everything or changes nothing."""

from contextlib import closing
from datetime import date
import json
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx

from planner import backup, restore
from planner.db import DatabaseError, open_database
from planner.loading import load_planner_data
from planner.seed import seed_database
from planner.store import Change, ConflictError, save_operation
from planner.web import create_app
from tests.planner.test_web_edit import hidden_fields


TODAY = date(2026, 11, 24)
BASE_URL = "http://127.0.0.1:8896"
ORIGIN = {"Origin": BASE_URL}


def rows(path, *skip):
    with closing(sqlite3.connect(path)) as db:
        names = [name for name, in db.execute("SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name")]
        return {name: db.execute(f'SELECT * FROM "{name}"').fetchall() for name in names if name not in skip}


class RestoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.root / "架空.sqlite"
        seed_database(self.db, today=TODAY)

    def edit(self, yen):
        data = load_planner_data(self.db, today=TODAY)
        flow = next(flow for flow in data.flows if flow.actual_state == "pending")
        save_operation("row-plan", [Change("flows", {"forecast_yen": yen}, flow.id, data.flow_metadata[flow.id][0])],
                       path=self.db, today=TODAY)

    def saved(self):
        """A backup with one edit, followed by two more edits."""
        self.edit(111)
        result = backup.create(self.db, day=TODAY).path
        self.edit(222)
        self.edit(333)
        return result, backup.generation_id(result)

    def revision(self):
        return load_planner_data(self.db, today=TODAY).revision

    def restore(self, selected, revision=None):
        return restore.restore_current(self.db, selected, day=TODAY,
                                       expected_revision=self.revision() if revision is None else revision)

    def test_everything_returns_except_one_history_entry(self):
        file, selected = self.saved()
        current, before = self.revision(), rows(self.db)
        self.restore(selected)
        restored, source = rows(self.db), rows(file)
        changed = {"settings", "last_edit", "edit_history"}
        source["scenarios"] = [(*row[:-1], restored["edit_history"][-1][0]) for row in source["scenarios"]]
        self.assertEqual({name: value for name, value in restored.items() if name not in changed},
                         {name: value for name, value in source.items() if name not in changed})
        *history, added = restored["edit_history"]
        self.assertEqual(history, source["edit_history"])
        self.assertEqual((added[2], added[4]), ("restore", current + 1))
        self.assertRegex(json.loads(added[5])["source"], r"^2026-11-24 [0-9:]{8}（手動）$")
        self.assertEqual(self.revision(), current + 1)
        self.assertEqual(restored["last_edit"], [])
        left, right = (load_planner_data(path, today=TODAY) for path in (self.db, file))
        self.assertEqual((left.flows, left.accounts, left.plan_end, left.rounding_yen),
                         (right.flows, right.accounts, right.plan_end, right.rounding_yen))
        # The history is protected again, and the data can be edited as usual.
        with closing(sqlite3.connect(self.db)) as db:
            for sql in ("DELETE FROM edit_history", "UPDATE edit_history SET revision = 0"):
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute(sql)
        self.edit(444)
        # The state before the restore is a backup of its own.
        [safety] = (self.root / "backups").glob("*_restore_*.sqlite")
        self.assertEqual(rows(safety), before)
        self.restore(backup.generation_id(safety))
        last = rows(self.db)["edit_history"][-1][0]
        before["scenarios"] = [(*row[:-1], last) for row in before["scenarios"]]
        self.assertEqual(rows(self.db, *changed), {k: v for k, v in before.items() if k not in changed})

    def test_newer_backup_revision_is_also_exceeded(self):
        _, selected = self.saved()
        self.restore(selected)
        first = self.revision()
        self.restore(selected)
        self.assertEqual(self.revision(), first + 1)

    def test_failures_leave_the_current_data(self):
        file, selected = self.saved()
        before = rows(self.db)
        replace, compare = restore._replace_rows, backup._compare

        def broken(connection):
            replace(connection)
            raise sqlite3.OperationalError("disk full")

        def different(left, right, *args):
            result = compare(left, right, *args)
            # Only the last comparison looks at the database in use.
            attached = {name for _, name, _ in right.execute("PRAGMA database_list")}
            return (result[0], 1) if "chosen" in attached else result

        for name, change in (("途中の失敗", patch.object(restore, "_replace_rows", broken)),
                             ("照合の失敗", patch.object(backup, "_compare", different)),
                             ("控えの作成の失敗", patch.object(backup, "_publish", side_effect=OSError))):
            with self.subTest(name), change:
                with self.assertRaises(DatabaseError):
                    self.restore(selected)
            self.assertEqual(rows(self.db), before)
        with self.assertRaises(ConflictError):
            self.restore(selected, revision=0)
        with self.assertRaises(DatabaseError):
            self.restore("0" * 32)
        file.write_bytes(file.read_bytes()[:5000])
        with self.assertRaises(DatabaseError):
            self.restore(selected)
        self.assertEqual(rows(self.db), before)
        self.assertEqual(list(self.root.glob(".planner-tmp-*")), [])
        self.edit(555)

    def test_a_save_waiting_for_the_restore_is_refused(self):
        _, selected = self.saved()
        revision = self.revision()
        replace = restore._replace_rows

        def meanwhile(connection):
            replace(connection)
            with closing(sqlite3.connect(self.db, timeout=0)) as other:
                with self.assertRaises(sqlite3.OperationalError):
                    other.execute("BEGIN IMMEDIATE")

        with patch.object(restore, "_replace_rows", meanwhile):
            self.restore(selected)
        with self.assertRaises(ConflictError):
            save_operation("row-plan", [Change("flows", {"forecast_yen": 1}, 1, 1)], path=self.db, today=TODAY,
                           expected_day=TODAY, expected_revision=revision)

    async def test_screen_shows_the_difference_and_restores(self):
        _, selected = self.saved()
        before = rows(self.db)
        path = "/edit/restore/" + selected
        app = create_app(self.db, today=TODAY)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL) as client:
            settings = await client.get("/settings")
            self.assertIn("CSVからは戻せません", settings.text)
            [form] = re.findall(rf'<form method="post" action="{path}">.*?</form>', settings.text, re.S)
            fields = hidden_fields(httpx.Response(200, text=form))
            stale = hidden_fields(await client.get("/edit/new"))
            self.assertEqual((await client.post(path, data=fields)).status_code, 403)
            page = await client.post(path, data=fields, headers=ORIGIN)
            self.assertEqual(page.status_code, 200)
            for text in ("今のデータ", "戻した後", "最後の変更", "今日の残高", "生活資金合計", "自動で作ります", "より後の履歴"):
                self.assertIn(text, page.text)
            self.assertEqual(rows(self.db), before)
            confirmed = hidden_fields(page)
            for wrong in ({"token": "0" * 64}, {"token": ""}):
                self.assertEqual((await client.post(path, data=confirmed | wrong, headers=ORIGIN)).status_code, 403)
            other = "/edit/restore/" + "0" * 32
            self.assertEqual((await client.post(other, data=confirmed, headers=ORIGIN)).status_code, 403)
            self.assertEqual(rows(self.db), before)
            done = await client.post(path, data=confirmed, headers=ORIGIN)
            self.assertEqual(done.status_code, 200)
            self.assertIn("控えに戻しました", done.text)
            self.assertIn("<td>復元前</td>", done.text)
            self.assertNotIn(str(self.root), done.text)
            self.assertIn("控えからの復元", (await client.get("/history")).text)
            # Pages opened before the restore can neither save nor restore again.
            self.assertEqual((await client.post(path, data=confirmed, headers=ORIGIN)).status_code, 409)
            refused = await client.post("/edit/new", headers=ORIGIN, data=stale | {
                "op": "plan", "kind": "expense", "forecast_on": "2026-12-01", "forecast_yen": "1",
                "account_id": "1", "item_id": "4", "step": "preview"})
            self.assertEqual(refused.status_code, 409)
