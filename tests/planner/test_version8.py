import sqlite3
import unittest
from contextlib import closing
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from planner.db import DatabaseError, open_database
from planner.loading import load_planner_data
from planner.store import Change, save_operation, undo_operation

TODAY = date(2026, 12, 28)


class MonthValidation(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "plan.sqlite"

    def make(self, rows):
        from tests.planner.flow_fixture import set_months
        with open_database(self.path, today=TODAY) as db:
            db.execute("UPDATE settings SET revision=3")
            db.execute("""INSERT INTO accounts(id,code,name,active_from,planning,opening_on,opening_yen)
                          VALUES (1,'a','架空甲','2026-01-01',1,'2026-12-01',900000)""")
            db.execute("INSERT INTO items(id,code,name,kind,active_from) VALUES (1,'i','架空','expense','2026-01-01')")
            db.execute("""INSERT INTO recurrences(id,item_id,account_id,start_on,cadence,anchor_on,day_rule,weekend,amount_yen)
                          VALUES (1,1,1,'2027-01-01','monthly','2027-01-10','anchor','next',500)""")
            db.executemany("""INSERT INTO flows(kind,item_id,account_id,forecast_on,forecast_yen,origin,schedule_id,occurrence_key)
                              VALUES ('expense',1,1,?,500,'recurring',1,?)""",
                           [(f"{y}-{m:02}-10", f"{y}-{m:02}") for y in (2027, 2028) for m in range(1, 13)])
            db.executemany("INSERT INTO flows(kind,item_id,account_id,forecast_on,forecast_yen) VALUES ('expense',1,1,?,?)",
                           [(f"2027-{n % 12 + 1:02}-{n % 28 + 1:02}", n % 900 + 1) for n in range(rows)])
            set_months(db)

    def test_a_value_of_a_later_version_is_not_guessed(self):
        self.make(5)
        for value in ("+1:0", "=6:100,6:200", "+2:1,1:2", "=", "+13:1", "EACH", " "):
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("UPDATE recurrences SET months = ?", (value,))
            before = self.path.read_bytes()
            for use in (lambda: load_planner_data(self.path, today=TODAY), lambda: open_database(self.path).__enter__()):
                with self.assertRaisesRegex(DatabaseError, "新しい版のアプリで開いてください"):
                    use()
            self.assertEqual(self.path.read_bytes(), before)

    def test_the_value_is_saved_and_undone(self):
        self.make(1)
        save_operation("recurrence-revise", [Change("recurrences", dict(months="each"), 1, 1)], path=self.path, today=TODAY)
        self.assertEqual(load_planner_data(self.path, today=TODAY).recurrences[1][0].months, "each")
        undo_operation(path=self.path, request_key="u", expected_day=TODAY, expected_revision=4, today=TODAY)
        self.assertEqual(load_planner_data(self.path, today=TODAY).recurrences[1][0].months, "")

    def test_no_invalid_month_can_be_saved(self):
        from planner.store import InputError
        self.make(1)
        for change in (Change("flows", dict(kind="expense", account_id=1, item_id=1,
                                            forecast_on=TODAY, forecast_yen=10)),
                       Change("flows", dict(month="2027-02"), 1, 1),
                       Change("flows", dict(month=None), 1, 1)):
            with self.assertRaises(InputError):
                save_operation("row-plan", [change], path=self.path, today=TODAY)

    def test_months_across_calendar_boundaries(self):
        self.make(1)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO items(id,code,name,kind,active_from) VALUES (2,'j','架空収入','income','2026-01-01')")
            db.execute("INSERT INTO flows(kind,item_id,account_id,forecast_on,forecast_yen) VALUES ('income',2,1,'2027-06-01',900)")
            db.execute("UPDATE recurrences SET months='+6:200'")
            db.execute("UPDATE flows SET forecast_yen=700 WHERE occurrence_key LIKE '%-06'")
            db.execute("UPDATE flows SET forecast_on='2029-01-04' WHERE occurrence_key='2028-12'")
            db.execute("""INSERT INTO recurrences(id,item_id,account_id,start_on,cadence,anchor_on,day_rule,weekend,amount_yen,months)
                          VALUES (2,1,1,'2026-01-01','yearly','2026-12-31','anchor','next',50,''),
                                 (3,1,1,'2026-01-01','monthly','2026-01-10','anchor','none',30,'=5:30')""")
            db.execute("""INSERT INTO flows(kind,item_id,account_id,forecast_on,forecast_yen,origin,schedule_id,occurrence_key,visibility)
                          VALUES ('expense',1,1,'2029-01-04',50,'recurring',2,'2028','visible'),
                                 ('expense',1,1,'2027-05-10',30,'recurring',3,'2027-05','retired')""")
            db.execute("""INSERT INTO flows(kind,item_id,account_id,forecast_on,forecast_yen,actual_on,actual_state,actual_yen)
                          VALUES ('expense',1,1,'2026-11-30',5,'2026-12-01','none',0),
                                 ('expense',1,1,'2026-11-30',5,'2026-12-02','confirmed',6)""")
            db.execute("""INSERT INTO accounts(id,code,name,active_from,planning,opening_on,opening_yen)
                          VALUES (2,'b','架空乙','2026-01-01',1,'2026-12-01',0)""")
            db.execute("INSERT INTO flows(kind,account_id,to_account_id,forecast_on,forecast_yen) VALUES('transfer',1,2,'2027-01-01',1)")
            from tests.planner.flow_fixture import set_months
            set_months(db)
        from planner.loading import read_planner_data
        from planner.web_items import _columns
        with closing(sqlite3.connect(self.path)) as db:
            old = read_planner_data(db)
        expected = []
        for row in old.flows:
            if row.kind == "transfer" or row.visibility != "visible":
                continue
            day = row.actual_on or row.forecast_on
            month = str(day)[:7]
            if row.id in old.flow_occurrences:
                owner, key = old.flow_occurrences[row.id]
                month = key if len(key) == 7 else key + str(old.recurrences[owner][0].anchor_on)[4:7]
            expected.append((month, str(row.id), str(day), str(row.actual_yen if row.actual_on else row.forecast_yen)))
        columns, _ = _columns(load_planner_data(self.path, today=TODAY), TODAY)
        self.assertCountEqual(expected, [(month, row["id"], row["day"], row["yen"]) for column in columns
                                         for month, rows in column["months"].items() for row in rows])
        data = load_planner_data(self.path, today=TODAY)
        self.assertEqual([r.month for r in data.flows[-8:]],
                         ["2028-12", "2027-01", "2027-06", "2028-12", "2027-05", "2026-12", "2026-12", None])
        self.assertEqual([r.months for r, _ in data.recurrences.values()], ["+6:200", "", "=5:30"])
