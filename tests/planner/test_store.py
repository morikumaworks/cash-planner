"""Save contract tests and a 10,000-row single-save measurement."""

import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from tests.planner.flow_fixture import set_months
from planner.db import open_database, open_readonly
from planner.loading import load_planner_data
from planner.seed import seed_database
from planner.store import (
    Change, ConflictError, InputError, NotAllowedError, NotFoundError, PeriodError,
    save_operation,
)


TODAY = date(2026, 11, 24)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory())) / "fictional.sqlite"
        seed_database(self.db, today=TODAY)

    def save(self, *changes, **options):
        options.setdefault("today", TODAY)
        return save_operation("edit", changes, path=self.db, **options)

    def test_receipt_replays_and_conflicts_without_displacing_last_edit(self):
        values = {"forecast_yen": 55, "memo": "fictional note"}
        first = self.save(Change("flows", values, 1, 1), request_key="one",
                          expected_revision=0, expected_day=TODAY)
        self.assertEqual((first.revision, first.business_day, first.rows),
                         (1, TODAY, (("flows", 1),)))
        second = self.save(Change("flows", {"forecast_yen": 56}, 1, 2))
        self.assertEqual(second.revision, 2)
        replay = self.save(Change("flows", dict(reversed(tuple(values.items()))), 1, 1),
                           request_key="one", expected_revision=0, expected_day=TODAY,
                           today=TODAY + timedelta(days=1))
        self.assertEqual(replay, first)
        with self.assertRaises(ConflictError):
            self.save(Change("flows", {"forecast_yen": 80}, 1, 1), request_key="one")
        with self.assertRaises(ConflictError):
            save_operation("other", [Change("flows", values, 1, 1)], path=self.db,
                           request_key="one", today=TODAY, expected_revision=0,
                           expected_day=TODAY)
        with open_readonly(self.db, today=TODAY) as connection:
            self.assertEqual(connection.execute("SELECT forecast_yen, version FROM flows WHERE id = 1")
                             .fetchone(), (56, 3))
            revision, payload = connection.execute(
                "SELECT after_revision, before_payload FROM last_edit"
            ).fetchone()
            self.assertEqual(revision, 2)
            self.assertEqual(json.loads(payload)["rows"][0]["before"]["forecast_yen"], 55)
            self.assertEqual(connection.execute("SELECT committed_revision FROM operation_receipts")
                             .fetchall(), [(1,)])

    def test_parallel_retries_insert_once(self):
        change = Change("flows", {"kind": "expense", "item_id": 4, "account_id": 1,
                                  "forecast_on": TODAY, "forecast_yen": 5, "month": str(TODAY)[:7]})
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(self.save, change, request_key="parallel") for _ in range(2)]
            first, second = (job.result() for job in jobs)
        self.assertEqual(first, second)
        with open_readonly(self.db, today=TODAY) as connection:
            self.assertEqual(connection.execute("SELECT revision FROM settings").fetchone(), (1,))
            operation, revision, payload = connection.execute(
                "SELECT operation, after_revision, before_payload FROM last_edit"
            ).fetchone()
            self.assertEqual((operation, revision), ("edit", 1))
            self.assertEqual(json.loads(payload), {
                "business_day": TODAY.isoformat(),
                "rows": [{"before": None, "id": first.rows[0][1], "table": "flows"}],
            })

    def test_multiple_rows_share_one_revision_and_undo_record(self):
        result = self.save(
            Change("flows", {"memo": "fictional edited memo"}, 1, 1),
            Change("balance_adjustments", None, 1, 1),
        )
        self.assertEqual(result.revision, 1)
        with open_readonly(self.db, today=TODAY) as connection:
            payload, = connection.execute("SELECT before_payload FROM last_edit").fetchone()
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM balance_adjustments").fetchone(),
                             (0,))
        flow, adjustment = json.loads(payload)["rows"]
        self.assertIsNone(flow["before"]["memo"])
        self.assertEqual(adjustment["before"]["observed_yen"], 350000)

    def test_rejects_stale_version_day_and_revision(self):
        change = Change("flows", {"memo": "fictional"}, 1, 1)
        for options in (
            {"expected_day": TODAY - timedelta(days=1)}, {"expected_revision": 1},
        ):
            with self.assertRaises(ConflictError):
                self.save(change, **options)
        with self.assertRaises(ConflictError):
            self.save(Change("flows", {"memo": "fictional"}, 1, 2))
        with patch("planner.store.business_day", return_value=TODAY) as clock:
            self.assertEqual(self.save(change, today=None).business_day, TODAY)
            clock.assert_called_once_with()

    def test_rejects_dates_and_rolls_back_entire_operation(self):
        first = Change("flows", {"memo": "fictional new memo"}, 1, 1)
        future = TODAY + timedelta(days=1)
        early = TODAY - timedelta(days=751)
        baseline = self.db.read_bytes()
        for invalid in (
            Change("flows", {"actual_on": future}, 2, 1),
            Change("flows", {"forecast_on": early}, 2, 1),
            Change("balance_adjustments", {"on_date": future}, 1, 1),
            Change("accounts", {"active_to": TODAY}, 1, 1),
            Change("items", {"active_to": TODAY}, 4, 1),
            Change("flows", {"kind": "transfer", "account_id": 1, "to_account_id": 4,
                             "forecast_on": TODAY, "forecast_yen": 5}),
        ):
            with self.subTest(table=invalid.table), self.assertRaises(PeriodError):
                self.save(first, invalid, request_key="new-key")
            self.assertEqual(self.db.read_bytes(), baseline)
        result = self.save(first, request_key="new-key")
        self.assertEqual(result.revision, 1)
        with open_readonly(self.db, today=TODAY) as connection:
            stored, = connection.execute("SELECT before_payload FROM last_edit").fetchone()
            self.assertEqual(json.loads(stored)["rows"][0]["before"]["version"], 1)
            self.assertIsNone(json.loads(stored)["rows"][0]["before"]["memo"])

    def test_distinguishes_inputs_missing_and_forbidden_without_echo(self):
        for kind, change in (
            (InputError, Change("flows", {"forecast_yen": "fictional-invalid"}, 1, 1)),
            (InputError, Change("flows", {"forecast_yen": True}, 1, 1)),
            (InputError, Change("flows", {"forecast_yen": 2**63}, 1, 1)),
            (InputError, Change("flows", {"actual_state": "pending"}, 1, 1)),
            (InputError, Change("recurrences", {"payday": 1}, 2, 1)),
            (NotFoundError, Change("flows", {"forecast_yen": 5}, 99999, 1)),
            (NotAllowedError, Change("fictional-invalid", {"version": 55}, 1, 1)),
            (NotAllowedError, Change("flows", {"version": 55}, 1, 1)),
        ):
            with self.subTest(kind=kind), self.assertRaises(kind) as caught:
                self.save(change)
            self.assertNotIn(str(self.db), str(caught.exception))
            self.assertNotIn("fictional-invalid", str(caught.exception))

    def test_recurring_constraints_and_loading(self):
        values = {"kind": "income", "item_id": 1, "account_id": 1, "forecast_on": TODAY,
                  "forecast_yen": 5, "origin": "recurring", "schedule_id": 1,
                  "month": "2050-11", "occurrence_key": "2050-11"}
        result = self.save(Change("flows", {**values, "forecast_edited": 1}))
        row = result.rows[0][1]
        flow = next(flow for flow in load_planner_data(self.db, today=TODAY).flows if flow.id == row)
        self.assertEqual((flow.origin, flow.forecast_edited), ("recurring", 1))
        for error, invalid in (
            (ConflictError, values),
            (InputError, {**values, "schedule_id": 999}),
            (InputError, {**values, "occurrence_key": None}),
            (InputError, {**values, "occurrence_key": "2050-13"}),
            (InputError, {**values, "month": "2050-12", "occurrence_key": "2050-12", "visibility": "retired",
                          "forecast_edited": 1}),
        ):
            with self.subTest(error=error), self.assertRaises(error):
                self.save(Change("flows", invalid))
        result = self.save(Change("flows", {**values, "month": "2050-12", "occurrence_key": "2050-12",
                                            "visibility": "retired"}))
        self.assertEqual(load_planner_data(self.db, today=TODAY).flows[-1].visibility, "retired")
        self.assertEqual(result.revision, 2)

    def test_measure_single_save_on_10000_flows(self):
        with open_database(self.db) as connection:
            count, = connection.execute("SELECT COUNT(*) FROM flows").fetchone()
            connection.executemany(
                """INSERT INTO flows (kind, item_id, account_id, forecast_on, forecast_yen)
                   VALUES ('expense', 4, 1, '2026-11-24', 5)""",
                [()] * (10_000 - count),
            )
            set_months(connection)
        durations = []
        for version in range(1, 4):
            change = Change("flows", {"forecast_yen": version}, 1, version)
            started = perf_counter()
            result = self.save(change, request_key=f"measurement-{version}")
            durations.append((perf_counter() - started) * 1000)
            self.assertEqual(result.revision, version)
        print("10,000 flows / one committed save with receipt: "
              + ", ".join(f"{duration:.1f} ms" for duration in durations))
