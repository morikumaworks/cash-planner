import sqlite3
import os
import subprocess
import sys
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from planner import calculate
from planner.db import DatabaseError, open_database, open_readonly
from planner.loading import load_planner_data
from planner.seed import seed_database


TODAY = date(2026, 11, 24)


class PlannerDatabaseTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.root = Path(directory)
        self.db = self.root / "private-parent" / "nested" / "private-db.sqlite"

    def seed(self, *args, path=None, today=TODAY.isoformat()):
        return subprocess.run(
            [sys.executable, "-B", "-m", "planner.seed", "--db", str(path or self.db),
             "--today", today, *args],
            capture_output=True, text=True, check=False,
        )

    def assert_safe_failure(self, result, *private_values):
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(result.stderr)
        for private_value in (*private_values, str(self.db), self.db.name, self.db.parent.parent.name):
            self.assertNotIn(str(private_value), result.stderr + result.stdout)
        self.assertNotIn("Traceback", result.stderr)

    def test_unknown_version_and_corruption_refuse_writes(self):
        with open_database(self.db, today=TODAY):
            pass
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("PRAGMA user_version = 900")
        for corrupt in (False, True):
            if corrupt:
                self.db.write_bytes(b"fictional non-SQLite content")
            before = self.db.read_bytes()
            with self.assertRaises(DatabaseError) as caught:
                with open_database(self.db, today=TODAY):
                    self.fail("invalid database accepted")
            self.assertNotIn(str(self.db), str(caught.exception))
            self.assertEqual(self.db.read_bytes(), before)
            self.assertEqual(list(self.db.parent.glob("backups/*.sqlite")), [])

    def test_first_open_and_reopen(self):
        with self.assertRaises(DatabaseError):
            with open_readonly(self.db):
                self.fail("a missing database must not be opened")
        self.assertFalse(self.db.parent.exists())
        with open_database(self.db, today=TODAY) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone(), (9,))
            self.assertEqual(connection.execute("PRAGMA foreign_keys").fetchone(), (1,))
            tables = connection.execute(
                "SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
            self.assertEqual({name for name, in tables}, {
                "accounts", "items", "flows", "balance_adjustments", "transfer_routes", "settings",
                "recurrences", "last_edit", "operation_receipts", "subscriptions", "subscription_billing", "scenarios", "scenario_changes",
                "edit_history",
            })
            self.assertTrue({"schedule_id", "occurrence_key", "forecast_edited"}.issubset(
                {row[1] for row in connection.execute("PRAGMA table_info(flows)")}
            ))
        with self.subTest(check="POSIX権限"):
            if os.name == "nt":
                self.skipTest("WindowsではPOSIX権限を判定できない")
            self.assertEqual(self.db.parent.stat().st_mode & 0o777, 0o700)
        with self.subTest(check="POSIX権限"):
            if os.name == "nt":
                self.skipTest("WindowsではPOSIX権限を判定できない")
            self.assertEqual(self.db.parent.parent.stat().st_mode & 0o777, 0o700)
        with open_database(self.db, today=date(2020, 1, 1)) as connection:
            self.assertEqual(connection.execute("SELECT plan_end_month FROM settings").fetchone(),
                             ("2028-12",))
        with open_readonly(self.db) as connection:
            self.assertEqual(connection.execute("PRAGMA foreign_keys").fetchone(), (1,))
            with self.assertRaises(sqlite3.OperationalError):
                connection.execute("DELETE FROM settings")

    def test_repository_path_refused(self):
        filename = Path(__file__).resolve().parents[2] / "planner" / "test-do-not-create.db"
        with self.assertRaisesRegex(DatabaseError, "リポジトリ外"):
            with open_database(filename, today=TODAY):
                self.fail("repository destination must be refused")

    def test_constraints(self):
        self.assertEqual(self.seed().returncode, 0)
        statements = (
            "UPDATE flows SET account_id = 9999 WHERE id = 1",
            "UPDATE flows SET item_id = 1 WHERE id = 1",
            "DELETE FROM accounts WHERE id = 1",
            "UPDATE accounts SET opening_yen = NULL WHERE id = 1",
            "UPDATE accounts SET floor_yen = 0.5 WHERE id = 1",
            "UPDATE accounts SET planning = 2 WHERE id = 1",
            "UPDATE accounts SET code = 'everyday' WHERE id = 2",
            "UPDATE items SET card_code = 'sample' WHERE id = 1",
            "UPDATE flows SET forecast_on = '2026-02-30' WHERE id = 1",
            "UPDATE flows SET actual_state = 'confirmed', actual_yen = NULL WHERE id = 1",
            "UPDATE flows SET visibility = 'excluded' WHERE id = 1",
            "UPDATE flows SET to_account_id = account_id WHERE kind = 'transfer'",
            "UPDATE flows SET forecast_yen = 0 WHERE kind = 'transfer'",
            "UPDATE transfer_routes SET lead_days = 0",
            "INSERT INTO transfer_routes VALUES (2, 2, 1, 2, 2, 1, 1)",
            "INSERT INTO transfer_routes VALUES (2, 3, 1, 1, 2, 1, 1)",
            """INSERT INTO balance_adjustments (account_id, on_date, observed_yen, delta_yen)
               SELECT account_id, on_date, observed_yen, delta_yen FROM balance_adjustments""",
            "UPDATE settings SET round_unit_yen = 0",
        )
        with open_database(self.db) as connection:
            for statement in statements:
                with self.subTest(statement=statement), self.assertRaises(sqlite3.IntegrityError):
                    connection.execute(statement)
        with self.assertRaises(DatabaseError) as error:
            with open_database(self.db) as connection:
                connection.execute("UPDATE accounts SET private_probe_column = 'private_probe_value'")
        self.assertNotIn("private_probe", str(error.exception))
        self.assertNotIn(str(self.db), str(error.exception))

    def test_existing_unmarked_database_is_never_replaced(self):
        with open_database(self.db, today=TODAY):
            pass
        before = self.db.read_bytes()
        result = self.seed("--force")
        self.assert_safe_failure(result)
        self.assertIn("印がない", result.stderr)
        self.assertEqual(self.db.read_bytes(), before)

    def test_abnormal_databases_are_never_replaced(self):
        self.db.parent.mkdir(parents=True)
        for contents in (b"", b"fictional-private-value"):
            with self.subTest(length=len(contents)):
                self.db.write_bytes(contents)
                self.assert_safe_failure(self.seed("--force"), "fictional-private-value")
                self.assertEqual(self.db.read_bytes(), contents)
        self.db.unlink()

        for sql, message in (
            ("PRAGMA user_version = 90210", "版"),
            ("DROP INDEX flows_forecast", "整合性"),
            ("UPDATE flows SET account_id = 123456 WHERE id = 1", "整合性"),
            ("UPDATE accounts SET active_to = '2026-11-24' WHERE id = 1", "有効期間"),
        ):
            with self.subTest(sql=sql):
                self.assertEqual(self.seed().returncode, 0)
                with closing(sqlite3.connect(self.db)) as connection, connection:
                    connection.execute(sql)
                before = self.db.read_bytes()
                result = self.seed("--force")
                self.assert_safe_failure(result, "90210", "123456")
                self.assertIn(message, result.stderr)
                with self.assertRaisesRegex(DatabaseError, message):
                    with open_database(self.db):
                        self.fail("abnormal database must not be opened")
                self.assertEqual(self.db.read_bytes(), before)
                self.db.unlink()

    def test_invalid_cli_date_is_redacted(self):
        self.assert_safe_failure(self.seed(today="private-date-value"), "private-date-value")
        self.assertFalse(self.db.exists())

    def test_failed_seed_preserves_existing_database_and_does_not_publish_new_one(self):
        self.assertEqual(self.seed().returncode, 0)
        before = self.db.read_bytes()
        new_path = self.root / "incomplete.sqlite"
        with patch("planner.seed._populate", side_effect=sqlite3.OperationalError("private detail")):
            with self.assertRaises(DatabaseError):
                seed_database(self.db, today=TODAY, force=True)
            with self.assertRaises(DatabaseError):
                seed_database(new_path, today=TODAY)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertFalse(new_path.exists())

    def test_seed_is_deterministic_and_supports_calculation(self):
        second = self.root / "other 名前#.sqlite"
        self.assertEqual(self.seed().returncode, 0)
        self.assertEqual(self.seed(path=second).returncode, 0)
        self.assertEqual(self.db.read_bytes(), second.read_bytes())
        original = load_planner_data(self.db, today=TODAY)
        self.assertEqual(original, load_planner_data(second, today=TODAY))

        before = self.db.read_bytes()
        self.assert_safe_failure(self.seed())
        self.assertEqual(self.db.read_bytes(), before)
        with open_database(self.db) as connection:
            connection.execute("UPDATE accounts SET name = 'fictional edited name' WHERE id = 1")
        self.assertEqual(self.seed("--force").returncode, 0)
        self.assertEqual(replace(original, revision=original.revision + 1),
                         load_planner_data(self.db, today=TODAY))

        inputs = (original.accounts, original.flows, original.adjustments)
        plan = calculate(*inputs, today=TODAY, display_start=TODAY - timedelta(days=61),
                         plan_end=original.plan_end)
        self.assertTrue(plan.below_floor[1])
        self.assertEqual(plan.cells[TODAY + timedelta(days=1)][3].balance.status, "unknown")
        self.assertEqual(plan.cells[TODAY][3].balance.status, "unknown")
        self.assertEqual(plan.cells[TODAY + timedelta(days=21)][3].balance.status, "known")
        self.assertEqual(plan.cells[TODAY - timedelta(days=60)][4].balance.status, "known")
        self.assertEqual(plan.cells[TODAY - timedelta(days=59)][4].balance.status, "outside")
        categories = {
            leg.category
            for days in plan.cells.values()
            for cell in days.values()
            for leg in cell.legs
        }
        self.assertEqual(categories, {"actual", "provisional", "none", "forecast"})
        self.assertEqual(len(original.account_names), 5)
        self.assertTrue(all(item in original.item_names for item in original.flow_item_ids.values()))
        self.assertEqual(plan.cells[TODAY][1].observation_difference_yen, 0)
