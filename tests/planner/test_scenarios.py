"""A scenario never changes the plan, and its figures match a calculation by hand."""

from contextlib import closing
from dataclasses import replace
from datetime import date
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from tests.planner.flow_fixture import set_months
from planner import backup, calculate, restore
from planner.db import open_database
from planner.loading import load_planner_data
from planner.scenarios import ScenarioChange, apply, compare, delete_scenario, read_scenarios, save_scenario
from planner.store import Change, ConflictError, StoreError, preview_undo, save_operation


TODAY = date(2026, 12, 20)
MONTHS = [(2027 + n // 12, n % 12 + 1) for n in range(24)]


def add(day, yen, *, kind="expense", account=1, cadence="once", end=None):
    return ScenarioChange("add", day, end, name="架空の条件", flow_kind=kind, account_id=account,
                          amount_yen=yen, cadence=cadence)


def salary(kind, start, end=None, **values):
    return ScenarioChange(kind, start, end, item_id=1, **values)


class ScenarioTests(unittest.TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory())) / "架空.sqlite"
        with open_database(self.db, today=TODAY) as db:
            db.execute("UPDATE settings SET plan_end_month = '2028-12', round_unit_yen = 1")
            db.executemany("""INSERT INTO accounts (code, name, active_from, planning, opening_on, opening_yen)
                              VALUES (?, ?, '2026-12-01', ?, '2026-12-01', ?)""",
                           [("a", "架空甲", 1, 300_000), ("b", "架空外", 0, 1_000)])
            db.executemany("INSERT INTO items (code, name, kind, active_from) VALUES (?, ?, ?, '2026-12-01')",
                           [("pay", "給与", "income"), ("rent", "家賃", "expense")])
            db.executemany(
                "INSERT INTO flows (kind, item_id, account_id, forecast_on, forecast_yen) VALUES (?, ?, 1, ?, ?)",
                [row for year, month in MONTHS for row in (("income", 1, f"{year}-{month:02}-25", 200_000),
                                                           ("expense", 2, f"{year}-{month:02}-27", 150_000))])
            set_months(db)
            db.execute("""INSERT INTO flows (kind, item_id, account_id, forecast_on, forecast_yen,
                                             actual_state, actual_on, actual_yen)
                          VALUES ('income', 1, 1, '2026-12-25', 200000, 'confirmed', '2026-12-18', 190000)""")
            set_months(db)

    def data(self):
        return load_planner_data(self.db, today=TODAY)

    def rows(self):
        with closing(sqlite3.connect(self.db)) as db:
            names = [name for name, in db.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")
                     if not name.startswith("scenario") and name != "edit_history"]
            return {name: db.execute(f"SELECT * FROM {name}").fetchall() for name in names}

    def scenarios(self):
        with closing(sqlite3.connect(self.db)) as db:
            return read_scenarios(db)

    def balances(self, changes):
        data, _ = apply(self.data(), changes, TODAY)
        plan = calculate(data.accounts, data.flows, data.adjustments, today=TODAY,
                         display_start=date(2026, 12, 1), plan_end=data.plan_end)
        return {day: cells[1].balance.yen for day, cells in plan.cells.items()}

    def difference(self, changes, day):
        return self.balances(changes)[day] - self.balances(())[day]

    def test_plan_is_untouched_from_creation_to_deletion(self):
        before = self.rows()
        id_ = save_scenario(self.db, "昇給", [salary("amount", date(2027, 4, 1), mode="delta", value=10_000)],
                            today=TODAY)
        [scenario] = self.scenarios()
        compare(self.data(), scenario.changes, TODAY)
        save_scenario(self.db, "昇給2", [add(date(2027, 5, 1), 5)], id_=id_, version=1, today=TODAY)
        with self.assertRaises(ConflictError):
            save_scenario(self.db, "古い画面", [], id_=id_, version=1, today=TODAY)
        with self.assertRaises(ConflictError):
            delete_scenario(self.db, id_, 1, today=TODAY)
        self.assertEqual([(s.name, s.version, len(s.changes)) for s in self.scenarios()], [("昇給2", 2, 1)])
        delete_scenario(self.db, id_, 2, today=TODAY)
        self.assertEqual(self.scenarios(), [])
        self.assertEqual(self.rows(), before)

    def test_no_change_equals_the_plan(self):
        self.assertEqual(self.balances(()), self.balances([]))
        result = compare(self.data(), (), TODAY)
        self.assertEqual(result["plan"], result["scenario"])

    def test_raise_from_april(self):
        change = [salary("amount", date(2027, 4, 1), mode="delta", value=10_000)]
        self.assertEqual(self.difference(change, date(2027, 12, 31)), 90_000)
        self.assertEqual(self.difference(change, date(2027, 4, 24)), 0)
        self.assertEqual(self.difference([salary("amount", date(2027, 4, 1), date(2027, 4, 30), mode="set",
                                                 value=0)], date(2027, 12, 31)), -200_000)

    def test_new_job(self):
        changes = [salary("stop", date(2027, 4, 1)),
                   add(date(2027, 5, 31), 250_000, kind="income", cadence="monthly")]
        data, counts = apply(self.data(), changes, TODAY)
        self.assertEqual(counts, [21, 20])
        april = [flow for flow in data.flows if (flow.forecast_on.year, flow.forecast_on.month) == (2027, 4)]
        self.assertEqual([flow.kind for flow in april], ["expense"])
        added = [flow.forecast_on for flow in data.flows if flow.id < 0]
        self.assertEqual((added[1], added[9]), (date(2027, 6, 30), date(2028, 2, 29)))
        result = compare(self.data(), changes, TODAY)
        self.assertEqual(result["plan"]["short"], [])
        # 490,000 + 3 * 50,000 - 150,000 - 150,000 stays positive until the pay starts on 31 May.
        self.assertEqual(result["scenario"]["lowest"][1][1].yen, 340_000)
        late = [salary("stop", date(2027, 1, 1))]
        [run] = compare(self.data(), late, TODAY)["scenario"]["short"]
        self.assertEqual((run["start"], run["first_yen"]), (date(2027, 4, 27), 110_000))

    def test_expenses_on_both_sides_of_the_year(self):
        changes = [add(date(2027, 12, 31), 1_000), add(date(2028, 1, 1), 20_000)]
        result = compare(self.data(), changes, TODAY)
        ends = {year: result["scenario"]["year_ends"][year].yen - result["plan"]["year_ends"][year].yen
                for year in (2026, 2027, 2028)}
        self.assertEqual(ends, {2026: 0, 2027: -1_000, 2028: -21_000})
        self.assertEqual(result["scenario"]["expense"] - result["plan"]["expense"], 21_000)

    def test_actual_rows_and_period_ends(self):
        changed, [count] = apply(self.data(), [salary("amount", date(2026, 12, 1), date(2027, 2, 25),
                                                      mode="set", value=1)], TODAY)
        self.assertEqual(count, 2)
        self.assertEqual([flow.forecast_on for flow in changed.flows if flow.forecast_yen == 1],
                         [date(2027, 1, 25), date(2027, 2, 25)])
        [actual] = [flow for flow in changed.flows if flow.actual_state == "confirmed"]
        self.assertEqual((actual.forecast_yen, actual.actual_yen), (200_000, 190_000))
        self.assertEqual(apply(self.data(), [salary("stop", date(2026, 12, 1), date(2026, 12, 31))], TODAY)[1], [0])

    def test_order_and_refused_changes(self):
        up, fixed = (salary("amount", date(2027, 1, 1), mode="delta", value=5),
                     salary("amount", date(2027, 1, 1), mode="set", value=100))
        first = date(2027, 1, 25)
        self.assertEqual(self.difference([up, fixed], first), 100 - 200_000)
        self.assertEqual(self.difference([fixed, up], first), 105 - 200_000)
        self.assertEqual(self.difference([salary("stop", first, first), up], first), -200_000)
        # Added rows are not touched by the other changes.
        self.assertEqual(self.difference([add(first, 7, kind="income"), salary("stop", first, first)], first),
                         7 - 200_000)
        for changes in ([salary("amount", first, mode="delta", value=-200_001)],
                        [salary("amount", first, mode="set", value=-1)]):
            with self.assertRaises(StoreError):
                save_scenario(self.db, "架空", changes, today=TODAY)
        with self.assertRaises(StoreError):
            save_scenario(self.db, " ", [], today=TODAY)
        self.assertEqual(self.scenarios(), [])

    def test_plan_edits_flow_into_the_scenario_and_stay_undoable(self):
        save_scenario(self.db, "昇給", [salary("amount", date(2027, 1, 1), mode="delta", value=10)], today=TODAY)
        [scenario] = self.scenarios()
        save_operation("row-plan", [Change("flows", {"forecast_yen": 300_000}, 1, 1)], path=self.db, today=TODAY)
        self.assertEqual(self.balances(scenario.changes)[date(2027, 1, 25)], 490_000 + 300_010)
        revision = self.data().revision
        save_scenario(self.db, "後から保存", [add(date(2027, 5, 1), 5)], today=TODAY)
        self.assertEqual(self.data().revision, revision)
        preview_undo(self.db, expected_revision=revision, today=TODAY)

    def test_accounts_outside_the_plan(self):
        result = compare(self.data(), [add(date(2027, 1, 5), 900_000, account=2)], TODAY)
        self.assertEqual(result["scenario"]["short"], [])
        self.assertEqual(result["scenario"]["lowest"]["total"], result["plan"]["lowest"]["total"])
        self.assertEqual(result["scenario"]["lowest"][2][1].yen, 1_000 - 900_000)

    def test_backup_brings_scenarios_back(self):
        save_scenario(self.db, "昇給", [salary("stop", date(2027, 1, 1))], today=TODAY)
        before = self.scenarios()
        selected = backup.generation_id(backup.create(self.db, day=TODAY).path)
        delete_scenario(self.db, before[0].id, 1, today=TODAY)
        restore.restore_current(self.db, selected, day=TODAY, expected_revision=self.data().revision)
        # A new version, so that no page from before the restore fits.
        after = self.scenarios()
        self.assertGreater(after[0].version, before[0].version)
        self.assertEqual([replace(scenario, version=1) for scenario in after],
                         [replace(scenario, version=1) for scenario in before])


if __name__ == "__main__":
    unittest.main()
