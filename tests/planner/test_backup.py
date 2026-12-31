import asyncio
import os
import errno
import json
import sqlite3
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import perf_counter
from unittest.mock import patch

import httpx

from tests.planner.flow_fixture import set_months
from planner.years import DEFAULT, shown_end
from planner import backup
from planner.db import DatabaseError, open_database
from planner.loading import load_planner_data
from planner.store import Change, save_operation
from planner.web import create_app


TODAY = date(2026, 11, 24)
BASE_URL = "http://127.0.0.1:8896"


def backup_files(directory):
    return [file for file in directory.iterdir() if os.name != "nt" or file.name != ".backup.lock"]


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.root / "fictional.sqlite"
        self.destination = self.root / "restored.sqlite"
        self.directory = self.root / "backups"
        with open_database(self.db, today=TODAY):
            pass

    def settings(self, **options):
        path = self.db.with_name(self.db.name + ".backup.json")
        path.write_text(json.dumps(options), encoding="utf-8")
        path.chmod(0o600)

    def populate(self):
        with open_database(self.db) as connection:
            connection.executescript("""
                UPDATE settings SET plan_end_month='2026-11', round_unit_yen=1, revision=12;
                INSERT INTO accounts VALUES
                    (1,'a','A','2026-11-01',NULL,0,1,'2026-11-01',200,3,1),
                    (2,'b','B','2026-11-01',NULL,0,1,'2026-11-01',0,1,2);
                INSERT INTO items(id,code,name,kind,active_from) VALUES (1,'e','Expense','expense','2026-11-01');
                INSERT INTO flows(id,kind,item_id,account_id,forecast_on,forecast_yen,actual_state,actual_on,actual_yen,memo,version)
                VALUES (7,'expense',1,2,'2026-11-27',100,'pending',NULL,NULL,'fictional memo',4),
                       (8,'expense',1,1,'2026-11-23',10,'confirmed','2026-11-24',12,NULL,2);
                INSERT INTO balance_adjustments VALUES (1,1,'2026-11-24',190,2,NULL,NULL,1);
                INSERT INTO transfer_routes VALUES (1,1,2,1,1,1,1);
            """)
            connection.execute("UPDATE items SET category = 'card', card_code = 'fictional-card' WHERE id = 1")
            connection.execute(
                """INSERT INTO subscriptions
                   (name, purpose, amount_yen, renewal_anchor, cadence, usage_frequency, card_item_id, active_from)
                   VALUES ('架空', '', 2, '2026-11-27', 'monthly', '', 1, '2026-11-01')"""
            )
            connection.execute(
                """INSERT INTO subscription_billing (subscription_id, renewal_on, flow_id, amount_yen)
                   VALUES (1, '2026-11-27', 7, 2)"""
            )
            connection.execute(
                """INSERT INTO recurrences
                   (item_id, account_id, start_on, cadence, anchor_on, day_rule, weekend, amount_yen)
                   VALUES (1, 1, '2026-11-01', 'monthly', '2026-11-28', 'anchor', 'none', 100)"""
            )
            connection.execute(
                """INSERT INTO flows
                   (kind, item_id, account_id, forecast_on, forecast_yen, schedule_id, occurrence_key, origin)
                   VALUES ('expense', 1, 1, '2026-11-28', 100, 1, '2026-11', 'recurring')"""
            )
            set_months(connection)
            connection.executemany(
                """INSERT INTO flows (kind, item_id, account_id, forecast_on, forecast_yen)
                   VALUES ('expense', 1, 1, '2026-11-28', 0)""",
                [()] * 9997,
            )
            set_months(connection)
        self.change("Fictional stored memo")
        self.db.chmod(0o600)

    def change(self, memo):
        return save_operation("row-plan", [Change("flows", {"memo": memo}, 7, 4)], path=self.db,
                              request_key="fictional operation", today=TODAY)

    def test_round_trip_10000_rows_and_cli_counts_only(self):
        self.populate()
        made = backup.create(self.db, label="fictional")
        self.assertEqual(made.warnings, ())
        with self.subTest(check="POSIX権限"):
            if os.name == "nt":
                self.skipTest("WindowsではPOSIX権限を判定できない")
            self.assertEqual(made.path.stat().st_mode & 0o777, 0o600)
        with self.subTest(check="POSIX権限"):
            if os.name == "nt":
                self.skipTest("WindowsではPOSIX権限を判定できない")
            self.assertEqual(self.directory.stat().st_mode & 0o777, 0o700)
        files = {row.kind: row for row in backup.generations(self.db)}
        self.assertEqual(files["manual"].counts["flows"], 10_000)
        self.assertEqual(files["manual"].counts["recurrences"], 1)
        self.assertEqual(files["manual"].counts["last_edit"], 1)
        self.assertEqual(files["manual"].counts["subscriptions"], 1)
        self.assertEqual(files["manual"].counts["subscription_billing"], 1)

        result = backup.restore(made.path, self.destination, day=TODAY)
        self.assertEqual(result[1], 0)
        self.assertEqual(backup.verify(self.destination, against=self.db, day=TODAY), result)
        before = self.destination.read_bytes()
        with self.assertRaisesRegex(DatabaseError, "既存"):
            backup.restore(made.path, self.destination, day=TODAY)
        self.assertEqual(self.destination.read_bytes(), before)
        dangling = self.root / "dangling.sqlite"
        missing = self.root / "missing.sqlite"
        with self.subTest(check="シンボリックリンク"):
            try:
                dangling.symlink_to(missing)
            except (OSError, NotImplementedError):
                self.skipTest("この環境ではシンボリックリンクを作成できない")
            with self.assertRaisesRegex(DatabaseError, "既存"):
                backup.restore(made.path, dangling, day=TODAY)
            self.assertFalse(missing.exists())
        sidecar_only = self.root / "sidecar.sqlite"
        sidecar = sidecar_only.with_name(sidecar_only.name + "-wal")
        sidecar.write_bytes(b"fictional existing WAL")
        with self.assertRaisesRegex(DatabaseError, "既存"):
            backup.restore(made.path, sidecar_only, day=TODAY)
        self.assertFalse(sidecar_only.exists())
        self.assertEqual(sidecar.read_bytes(), b"fictional existing WAL")

        cmd = [sys.executable, "-B", "-m", "planner.backup"]
        result = subprocess.run(cmd + ["create", "--db", str(self.db), "--label", "cli"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        cli_restored = self.root / "cli-restored.sqlite"
        result = subprocess.run(cmd + ["restore", "--from", str(made.path), "--to", str(cli_restored)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("不一致 0件", result.stdout)

        cmd += ["verify", "--file", str(made.path), "--against", str(self.destination)]
        for changed in (False, True):
            if changed:
                with open_database(self.destination) as db:
                    db.execute("UPDATE flows SET actual_yen = actual_yen + 1 WHERE id = 8")
            result = subprocess.run(cmd, capture_output=True, text=True)
            self.assertEqual(result.returncode, int(changed))
            self.assertRegex(result.stdout, r"^一致 [0-9]+件 / 不一致 [0-9]+件\n$")
            self.assertEqual(result.stderr, "")

    def test_wal_snapshot_with_concurrent_commit(self):
        self.populate()
        pinned = Event()
        committed = Event()
        original_copy = backup._copy_database

        def pause(source, temporary):
            pinned.set()
            if not committed.wait(5):
                raise AssertionError("fictional concurrent commit did not finish")
            original_copy(source, temporary)

        with closing(sqlite3.connect(self.db)) as writer, ThreadPoolExecutor(1) as pool:
            writer.execute("PRAGMA journal_mode = WAL")
            writer.execute("PRAGMA wal_autocheckpoint = 0")
            writer.execute("UPDATE flows SET forecast_yen = 1234 WHERE id = 7")
            writer.commit()
            self.assertGreater(self.db.with_name(self.db.name + "-wal").stat().st_size, 0)
            with patch("planner.backup._copy_database", side_effect=pause):
                job = pool.submit(backup.create, self.db)
                try:
                    self.assertTrue(pinned.wait(5))
                    writer.execute("UPDATE flows SET forecast_yen = 4321 WHERE id = 7")
                    writer.commit()
                finally:
                    committed.set()
                made = job.result(timeout=5)
            with closing(sqlite3.connect(made.path)) as copied:
                self.assertEqual(copied.execute("SELECT forecast_yen FROM flows WHERE id = 7").fetchone(), (1234,))
            self.assertGreater(backup.verify(made.path, against=self.db, day=TODAY)[1], 0)

    def test_failed_or_interrupted_copy_leaves_previous_generation(self):
        self.settings(milestone_limit=1)
        good = backup.create(self.db).path
        before = good.read_bytes()
        with patch("planner.backup._sync_directory", side_effect=OSError(errno.ENOSPC, "fictional")):
            with self.assertRaises(DatabaseError):
                backup.create(self.db)
        self.assertEqual(list(backup_files(self.directory)), [good])
        for effect, error in (
            (OSError(errno.ENOSPC, "fictional"), DatabaseError),
            (PermissionError(errno.EACCES, "fictional"), DatabaseError),
            (KeyboardInterrupt(), KeyboardInterrupt),
        ):
            def fail(source, temporary):
                temporary.write_bytes(b"fictional partial data")
                raise effect

            with self.subTest(error=effect), patch("planner.backup._copy_database", side_effect=fail):
                with self.assertRaises(error):
                    backup.create(self.db)
                with self.assertRaises(error):
                    backup.restore(good, self.destination)
                self.assertEqual(list(backup_files(self.directory)), [good])
                self.assertEqual(good.read_bytes(), before)
                self.assertFalse(self.destination.exists())
                self.assertEqual(list(self.root.glob(".planner-tmp-*")), [])

    def test_corrupt_wrong_version_foreign_database_and_foreign_key_failures(self):
        self.populate()
        bad = self.root / "fictional-invalid.sqlite"
        good = backup.create(self.db).path
        for problem in ("file", "version", "foreign", "fk"):
            with self.subTest(problem=problem):
                if problem == "file":
                    bad.write_bytes(b"fictional corrupt database")
                elif problem == "foreign":
                    bad.unlink()
                    with closing(sqlite3.connect(bad)) as db, db:
                        db.executescript("CREATE TABLE unrelated(id INTEGER); PRAGMA user_version = 2;")
                else:
                    bad.write_bytes(good.read_bytes())
                    with closing(sqlite3.connect(bad)) as db, db:
                        if problem == "version":
                            db.execute("PRAGMA user_version = 99")
                        else:
                            db.execute("UPDATE flows SET account_id = 999 WHERE id = 7")
                for operation in (lambda: backup.create(bad),
                                  lambda: backup.restore(bad, self.destination),
                                  lambda: backup.verify(bad)):
                    with self.assertRaises(DatabaseError) as raised:
                        operation()
                    self.assertNotIn(str(bad), str(raised.exception))
                    self.assertFalse(self.destination.exists())

    def test_daily_and_milestone_retention_and_bad_daily_recovery(self):
        with ThreadPoolExecutor(2) as pool:
            results = tuple(pool.map(lambda _: backup.create(self.db, kind="daily", day=TODAY), range(2)))
        self.assertEqual(results.count(None), 1)
        first = next(result.path for result in results if result is not None)
        self.assertIsNone(backup.create(self.db, kind="daily", day=TODAY))
        first.write_bytes(b"fictional corrupt generation")
        self.assertIsNone(backup.generations(self.db)[0].counts)
        replacement = backup.create(self.db, kind="daily", day=TODAY).path
        outside = self.directory / "fictional.sqlite"
        outside.write_bytes(b"fictional other file")
        another = self.root / "other.sqlite"
        with open_database(another):
            pass
        other = backup.create(another, kind="daily", day=TODAY).path
        for count in range(1, 8):
            backup.create(self.db, kind="daily", day=TODAY + timedelta(days=count))
        self.assertFalse(first.exists())
        self.assertFalse(replacement.exists())
        self.assertTrue(other.is_file())
        self.assertEqual(outside.read_bytes(), b"fictional other file")
        first_milestone = backup.create(self.db, kind="growth").path
        for _ in range(10):
            backup.create(self.db)
        self.assertFalse(first_milestone.exists())
        self.assertEqual(sum(row.kind == "daily" for row in backup.generations(self.db)), 7)
        self.assertEqual(sum(row.kind == "manual" for row in backup.generations(self.db)), 10)

    def test_legacy_settings_ignore_unused_destination(self):
        destination = self.root / "fictional-old-destination"
        destination.mkdir()
        self.settings(replica_dir=str(destination), milestone_limit=1)
        previous = backup.create(self.db).path
        cli = subprocess.run([sys.executable, "-B", "-m", "planner.backup", "create", "--db", str(self.db)],
                             capture_output=True, text=True)
        self.assertEqual(cli.returncode, 0)
        self.assertEqual(cli.stderr, "")
        self.assertNotIn(destination.name, cli.stdout)
        self.assertEqual(list(backup_files(destination)), [])
        self.assertFalse(previous.exists())
        current, = backup_files(self.directory)
        self.assertEqual(backup.verify(current, against=self.db, day=TODAY)[1], 0)

    def test_web_startup_manual_midnight_and_10000_row_overhead(self):
        self.populate()
        asyncio.run(self.check_web_lifecycle())

    async def check_web_lifecycle(self):
        from tests.planner.test_web_edit import hidden_fields

        current_day = TODAY

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.combine(current_day, datetime.min.time(), tzinfo=tz)

        self.db.chmod(0o644)
        self.settings(replica_dir=str(self.root / "fictional-private" / "fictional-replica"))
        with open_database(self.db, today=TODAY) as db, db:  # Every year that is shown is there: none is added.
            db.execute("UPDATE settings SET plan_end_month = ?", (str(shown_end(DEFAULT, TODAY))[:7],))
        app = create_app(self.db)
        origin = {"Origin": BASE_URL}
        with patch("planner.web.datetime", Clock), patch("planner.store.business_day", lambda: current_day):
            started = perf_counter()
            async with app.router.lifespan_context(app):
                startup = perf_counter() - started
                self.assertLess(startup, 2.0)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL) as client:
                    settings = await client.get("/settings")
                    self.assertEqual(settings.status_code, 200)
                    with self.subTest(check="POSIX権限"):
                        if os.name == "nt":
                            self.skipTest("WindowsではPOSIX権限を判定できない")
                        self.assertIn("権限を確認", settings.text)
                    self.assertNotIn("fictional-private", settings.text)
                    self.assertNotIn("fictional-replica", settings.text)
                    self.assertNotIn("複製先", settings.text)
                    self.assertIn("日次", settings.text)
                    self.assertIn("取引 10,000件", settings.text)
                    self.assertNotIn(str(self.db), settings.text)
                    self.assertNotIn(next(self.directory.glob("*_daily_*.sqlite")).name, settings.text)
                    self.assertEqual((await client.post("/edit/backup")).status_code, 403)
                    manual = await client.post("/edit/backup", headers=origin)
                    self.assertIn("バックアップを作成しました", manual.text)
                    self.assertIn("手動", manual.text)
                    def save_without_backup_hook(*args, **kwargs):
                        kwargs.pop("before_write")
                        return save_operation(*args, **kwargs)

                    with patch("planner.web.save_operation", side_effect=save_without_backup_hook):
                        baseline = await self.save_row(client, hidden_fields, current_day, "fictional baseline save")
                    with patch("planner.backup.create", side_effect=AssertionError) as create:
                        usual = await self.save_row(client, hidden_fields, current_day, "fictional first save")
                        create.assert_not_called()

                    previous = set(self.directory.glob("*_daily_*.sqlite"))
                    current_day += timedelta(days=1)
                    await self.save_row(client, hidden_fields, current_day, "fictional midnight save")
                    made, = set(self.directory.glob("*_daily_*.sqlite")) - previous
                    with closing(sqlite3.connect(made)) as db:
                        self.assertEqual(db.execute("SELECT count(*) FROM flows").fetchone(), (10_002,))
                    current_day += timedelta(days=1)
                    with patch("planner.backup.create", side_effect=DatabaseError(str(self.db))):
                        await self.save_row(client, hidden_fields, current_day, "fictional failure save")
                        page = await client.get("/settings")
                        self.assertIn(backup.FAILURE, page.text)
                        self.assertNotIn(str(self.db), page.text)

        print(f"10,000 rows / startup backup {startup:.3f}s, ordinary web POST "
              f"{usual:.3f}s (no backup call), baseline POST {baseline:.3f}s")

    async def save_row(self, client, hidden_fields, day, memo):
        response = await client.get("/edit/new")
        self.assertEqual(response.status_code, 200)
        started = perf_counter()
        result = await client.post(
            "/edit/new", headers={"Origin": BASE_URL},
            data=hidden_fields(response) | {
                "op": "save_plan", "kind": "expense", "forecast_on": str(day + timedelta(days=3)),
                "forecast_yen": "0", "item_id": "1", "account_id": "1", "memo": memo,
            },
        )
        elapsed = perf_counter() - started
        self.assertEqual(result.status_code, 303)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM flows WHERE memo = ?", (memo,)).fetchone(), (1,))
        return elapsed
