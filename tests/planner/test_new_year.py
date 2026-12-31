import os
import unittest
from dataclasses import replace
from datetime import date, timedelta
from functools import lru_cache
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.planner.flow_fixture import set_months
from planner import Flow, horizon, web_items
from planner.db import open_database
from planner.loading import Recurrence, load_planner_data


# Written apart from planner/workdays.py: the equinoxes as a table, and each rule for a day in lieu on its own.
SPRING = {2027: 21, 2031: 21, 2035: 21}  # 20 in the other years up to 2040, except as listed.
AUTUMN = {2028: 22, 2032: 22, 2036: 22, 2040: 22}  # 23 in the other years.


@lru_cache(None)
def shut(on):
    y, m, d, monday = on.year, on.month, on.day, on.weekday() == 0
    if on.weekday() >= 5 or (m, d) in {(12, 31), (1, 1), (1, 2), (1, 3)}:
        return True
    named = {(2, 11), (2, 23), (3, SPRING.get(y, 20)), (4, 29), (5, 3), (5, 4), (5, 5), (8, 11),
             (9, AUTUMN.get(y, 23)), (11, 3), (11, 23)}
    if (m, d) in named or monday and ((m, d - 1) in named or m in (1, 10) and 8 <= d <= 14
                                      or m in (7, 9) and 15 <= d <= 21):
        return True
    if (m, d) == (5, 6):  # One of the three days before was a Sunday.
        return on.weekday() in (0, 1, 2)
    return m == 9 and on.weekday() == 1 and 16 <= d <= 22 and AUTUMN.get(y, 23) == d + 1


@lru_cache(None)
def payment(year, month, day, weekend):
    on = date(year, month, 1)
    while on.day < day and (on + timedelta(days=1)).month == month:
        on += timedelta(days=1)
    while weekend != "none" and shut(on):
        on += timedelta(days=1 if weekend == "next" else -1)
    return on


class NewYear(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "plan"
        self.today = date(2026, 12, 28)
        with open_database(self.path, today=self.today) as db, db:
            db.execute("""INSERT INTO accounts(id,code,name,active_from,planning,opening_on,opening_yen)
                          VALUES(1,'a','架空甲','2020-01-01',1,'2026-12-01',9000000)""")
            db.execute("INSERT INTO items(id,code,name,kind,active_from) VALUES(1,'i','架空','expense','2020-01-01')")
        self.data = load_planner_data(self.path, today=self.today)

    def test_matrix(self):
        full = os.getenv("CASH_PLANNER_ALL") == "1"
        kinds = list(product([1, 2, 3, 4, 5, 29, 30, 31, 32], ["previous", "next", "none"]))
        if not full:
            kinds = [(1, "previous"), (2, "previous"), (30, "next"), (31, "next"), (32, "next")]
        for end in range(2028, 2035):
            start = date(end-1, 1, 1)
            data = replace(self.data, plan_end=date(end, 12, 31))
            months = [(f"{y}-{m:02}", y, m) for y in range(end-1, end+3) for m in range(1, 13)]

            def rule(kind, since, yen):
                day, weekend = kind
                return Recurrence(1, 1, since, None, "monthly", date(2000, 1, min(day, 31)),
                                  "month_end" if day == 32 else "anchor", weekend, yen, 0)

            def additions(plan, year):
                changes, _ = horizon.growth(plan, date(year, 12, 31), lambda rows: False)
                return sorted((c.values["schedule_id"], c.values["occurrence_key"],
                               c.values["forecast_on"], c.values["forecast_yen"])
                              for c in changes if c.table == "flows")

            bad = runs = 0
            for one, double in product(kinds, (False, True)):
                old = rule(one, start, 100)
                changes, _ = web_items.rule_changes(data, self.today, 1, 1, old)
                values = [c.values for c in changes if c.table == "flows"]
                rows = [Flow(i, "expense", 1, v["forecast_on"], 100, month=v["month"]) for i, v in enumerate(values, 1)]
                base = replace(data, flows=rows, recurrences={1: (old, 1)},
                               flow_metadata={r.id: (1,) for r in rows}, flow_item_ids={r.id: 1 for r in rows},
                               flow_occurrences={r.id: (1, v["occurrence_key"]) for r, v in zip(rows, values)})
                other = [(3, k, date(y, m, 15), 900) for k, y, m in months] if double else []
                extra_rows = [Flow(i, "expense", 1, on, yen, month=k) for i, (_, k, on, yen) in enumerate(other[:24], 51)]
                if double:
                    base = replace(base, flows=rows + extra_rows,
                                   recurrences={1: (old, 1), 3: (rule((15, "none"), start, 900), 1)},
                                   flow_item_ids={r.id: 1 for r in rows + extra_rows},
                                   flow_occurrences=base.flow_occurrences | {
                                       r.id: (3, k) for r, (_, k, _, _) in zip(extra_rows, other)})
                for two, index in product(kinds, [None, 0, 5, 11, 12, 17, 23]):
                    runs += 1
                    first = index or 0
                    new = rule(two, date(*months[first][1:], 1), 200)
                    if index is None:
                        changes, _ = web_items.rule_changes(base, self.today, 1, 1, new, 1)
                    else:
                        changes, _ = web_items._revise(base, self.today, [1], base.flows, new, False)
                    self.assertFalse(any(c.row_id == 3 if c.table == "recurrences" else (c.row_id or 0) >= 51
                                         for c in changes))
                    got = {r.id: (base.flow_occurrences[r.id][1], r.forecast_on, 100) for r in rows}
                    rules = dict(base.recurrences)
                    links = dict(base.flow_occurrences)
                    for i, c in enumerate(changes):
                        v = c.values
                        if c.table == "recurrences":
                            rules[c.row_id or 2] = (replace(old, **v), 1)
                        elif not v or v.get("visibility") == "retired":
                            got.pop(c.row_id)
                            links.pop(c.row_id)
                        else:
                            key = v.get("occurrence_key") or got[c.row_id][0]
                            row_id = c.row_id or -i
                            if "occurrence_key" in v:
                                links[row_id] = v.get("schedule_id", 2 if 2 in rules else 1), key
                            on = v.get("forecast_on", got.get(c.row_id, (0, None))[1])
                            got[row_id] = key, on, v["forecast_yen"]
                    want = [(k, payment(y, m, *(one if i < first else two)), 100 if i < first else 200)
                            for i, (k, y, m) in enumerate(months)]
                    updated = [Flow(i, "expense", 1, on, yen, month=k) for i, (k, on, yen) in got.items()]
                    updated += extra_rows
                    plan = replace(base, recurrences=rules, flows=updated, flow_occurrences=links,
                                   flow_item_ids={r.id: 1 for r in updated})
                    step = additions(plan, end+1)
                    extra = [Flow(i, "expense", 1, on, yen, month=k) for i, (_, k, on, yen) in enumerate(step, 100)]
                    extended = replace(plan, plan_end=date(end+1, 12, 31), flows=updated + extra,
                                       flow_item_ids=plan.flow_item_ids | {r.id: 1 for r in extra},
                                       flow_occurrences=plan.flow_occurrences | {
                                           r.id: (owner, k) for r, (owner, k, _, _) in zip(extra, step)})
                    last = additions(extended, end+2)
                    owner = 1 if first == 0 else 2
                    self.assertEqual(sorted(links.values()), sorted(
                        [(1 if i < first else owner, k) for i, (k, _, _) in enumerate(months[:24])]
                        + [(3, k) for _, k, _, _ in other[:24]]))
                    future = [(owner, *v) for v in want]
                    bad += (sorted(got.values()) != want[:24] or step != future[24:36] + other[24:36]
                            or last != future[36:] + other[36:] or additions(plan, end+2) != future[24:] + other[24:])
            print(end, bad, runs, flush=True)
            with self.subTest(year=end):
                self.assertEqual(bad, 0)

    def send(self, action, **fields):
        from uuid import uuid4
        from planner import web_table
        data = load_planner_data(self.path, today=self.today)
        payload = dict(action=action, key=uuid4().hex, snapshot=f"{self.today}:{data.revision}", **fields)
        module = web_table if action in ("plan", "exclude", "undo") else web_items
        if module is web_items:
            payload.update(item="1", account="1")
        return module.update(payload, data, self.today, self.path, self.today, None)

    def snapshot(self):
        import sqlite3
        with open_database(self.path, today=self.today) as db:
            db.row_factory = sqlite3.Row
            return [[{k: r[k] for k in r.keys() if k != "version"}
                     for r in db.execute(f"SELECT * FROM {table} ORDER BY id")]
                    for table in ("flows", "recurrences")]

    def test_old_january(self):
        with open_database(self.path, today=self.today) as db, db:
            db.execute("UPDATE settings SET plan_end_month='2027-12'")
        self.send("rule", day="1", weekend="previous", yen="100", since="2027-01")
        with open_database(self.path, today=self.today) as db, db:
            db.execute("""INSERT INTO flows(kind,item_id,account_id,forecast_on,forecast_yen,origin,schedule_id,occurrence_key)
                          VALUES('expense',1,1,'2027-12-31',100,'recurring',1,'2028-01')""")
            set_months(db)
        for visibility in ("visible", "retired"):
            with open_database(self.path, today=self.today) as db, db:
                db.execute("UPDATE flows SET visibility=? WHERE occurrence_key='2028-01'", (visibility,))
            for action, fields in (("rule", {}), ("from", {"month": "2027-06"})):
                before = self.snapshot()
                self.send(action, day="end", weekend="next", yen="200", **fields)
                self.assertFalse(any(r["occurrence_key"] == "2028-01" for r in self.snapshot()[0]))
                self.send("undo")
                self.assertEqual(self.snapshot(), before)
            from shutil import copyfile
            copy = self.path.with_name(visibility)
            copyfile(self.path, copy)
            horizon.extend(copy, self.today)
            with open_database(copy, today=self.today) as db:
                rows = db.execute("SELECT forecast_on, visibility FROM flows WHERE occurrence_key='2028-01'")
                self.assertEqual(rows.fetchall(), [("2027-12-30", "visible")])

    def test_random_edits(self):
        import random
        rng = random.Random(36)
        model = {}

        def check():
            actual = sorted((r["month"], r["forecast_on"], r["forecast_yen"])
                            for r in self.snapshot()[0] if r["visibility"] == "visible")
            self.assertEqual(actual, sorted((k, *v) for k, v in model.items()))

        def fill(first, year, day, weekend, yen):
            for y in range(2027, year+1):
                for m in range(1, 13):
                    key = f"{y}-{m:02}"
                    if key >= first:
                        model[key] = str(payment(y, m, day, weekend)), yen

        self.send("rule", day="1", weekend="previous", yen="100", since="2027-01")
        fill("2027-01", 2028, 1, "previous", 100)
        check()
        for n in range(12):
            year = 2028 + (n >= 4) + (n >= 8)
            day, weekend = rng.choice([(1, "previous"), (31, "next"), (2, "previous")])
            month = "2027-01" if n == 0 else rng.choice(["2027-01", "2027-12", "2028-01"])
            self.send("from", month=month, day=str(day), weekend=weekend, yen=str(200+n), align="1")
            fill(month, year, day, weekend, 200+n)
            check()
            if n in (3, 7):
                horizon.extend(self.path, date(year-2, 7, 1))
                fill(f"{year+1}-01", year+1, day, weekend, 200+n)
                check()
            actions = ["plan", "exclude", "irregular", "stop", "clear"]
            rng.shuffle(actions)
            for action in actions:
                before, old = self.snapshot(), model.copy()
                key = rng.choice(["2027-12", "2028-01", "2028-12"])
                if action in ("plan", "exclude"):
                    id_ = str(next(r["id"] for r in before[0] if r["occurrence_key"] == key))
                    if action == "plan":
                        self.send(action, id=id_, day=key+"-15", yen="777")
                        model[key] = key+"-15", 777
                    else:
                        self.send(action, id=id_)
                        del model[key]
                    check()
                    self.send("again", id=id_)
                    model = old
                    check()
                    continue
                if action == "irregular":
                    self.send(action)
                elif action == "clear":
                    self.send(action, since=key)
                    model.clear()
                else:
                    self.send(action, since=key)
                    model = {k: v for k, v in model.items() if k < key}
                check()
                if action == "stop" and n == 0:
                    self.send("rule", day=str(day), weekend=weekend, yen=str(200+n), since="again")
                    model = old
                    check()
                    continue
                self.send("undo")
                model = old
                self.assertEqual(self.snapshot(), before)
                check()

    def test_irregular_at_period_end(self):
        with open_database(self.path, today=self.today) as db, db:
            db.execute("UPDATE items SET active_to='2027-12-31'")
        self.send("rule", day="1", weekend="previous", yen="100", since="2027-01")
        notice = self.send("irregular")["notice"]
        self.assertNotIn("になります", notice)
        self.assertIn(("2028-01", "2027-12-30"), [(r["month"], r["forecast_on"]) for r in self.snapshot()[0]])
        self.assertIn("2027-12-30", [r["forecast_on"] for r in self.snapshot()[0]])

    def test_reuse(self):
        self.send("rule", day="1", weekend="previous", yen="100", since="2027-01")
        self.send("stop", since="2027-07")
        self.send("rule", day="1", weekend="previous", yen="200", since="again")
        self.assertEqual([(r["forecast_on"], r["forecast_yen"]) for r in self.snapshot()[0]
                          if r["occurrence_key"] == "2028-01"], [("2027-12-30", 200)])

    def loose(self, dates):
        with open_database(self.path, today=self.today) as db, db:
            db.executemany("""INSERT INTO flows(kind,item_id,account_id,forecast_on,forecast_yen)
                              VALUES('expense',1,1,?,500)""", [(str(d),) for d in dates])
            set_months(db)

    def test_adopt_next_weekday(self):
        dates = [payment(y, m, 30, "next") for y in (2027, 2028) for m in range(1, 13)]
        self.loose(d for d in dates if d.year <= 2028)
        from tests.planner.flow_fixture import adopt
        adopt(self.path, self.today)
        self.assertEqual([(r["occurrence_key"], r["forecast_on"]) for r in self.snapshot()[0]],
                         [(f"{y}-{m:02}", str(payment(y, m, 30, "next")))
                          for y in (2027, 2028) for m in range(1, 13) if payment(y, m, 30, "next").year <= 2028])

    def test_move_loose(self):
        self.loose(date(2027, m, 28) for m in range(1, 13))
        for action, fields in (("rule", {"since": "2027-01"}), ("from", {"month": "2027-01", "align": "1"})):
            self.send(action, day="5", weekend="none", yen="600", **fields)
            self.assertEqual([(r["forecast_on"], r["forecast_yen"], r["forecast_edited"])
                              for r in self.snapshot()[0] if r["forecast_on"].startswith("2027")],
                             [(f"2027-{m:02}-05", 600, 0) for m in range(1, 13)])
            self.send("undo")

    def listing(self, action, owner, rule):
        from planner.recurrences import preview_changes
        from planner.store import save_operation
        data = load_planner_data(self.path, today=self.today)
        changes = preview_changes(data, self.today, action, owner, rule).changes
        save_operation("recurrence-" + action, changes, path=self.path, today=self.today)

    def test_two_rules(self):
        from planner import calculate
        first = Recurrence(1, 1, date(2027, 1, 1), None, "monthly", date(2000, 1, 10), "anchor", "none", 100, 0)
        self.listing("new", None, first)
        self.listing("new", None, first)
        data = load_planner_data(self.path, today=self.today)
        plan = calculate(data.accounts, data.flows, data.adjustments, today=self.today,
                         display_start=self.today, plan_end=data.plan_end)
        self.assertEqual(plan.cells[date(2027, 1, 10)][1].balance.yen, 9000000-200)
        self.loose([date(2027, 1, 15)])
        before = self.snapshot()
        for action, rule in (("revise", replace(first, amount_yen=900, anchor_on=date(2000, 1, 20))),
                             ("end", replace(first, end_on=date(2027, 6, 30)))):
            self.listing(action, 1, rule)
            rows = self.snapshot()[0]
            self.assertEqual([r for r in rows if r["schedule_id"] != 1],
                             [r for r in before[0] if r["schedule_id"] != 1])
            self.assertEqual([r["forecast_yen"] for r in rows if r["schedule_id"] == 1
                              and r["visibility"] == "visible"], [rule.amount_yen] * (6 if rule.end_on else 24))
            self.send("undo")
            self.assertEqual(self.snapshot(), before)
        self.listing("new", None, replace(first, cadence="yearly"))
        self.loose([date(2029, 1, 15)])
        horizon.extend(self.path, date(2027, 1, 1))
        self.assertEqual(sorted(r["schedule_id"] or 0 for r in self.snapshot()[0]
                                if r["forecast_on"].startswith("2029")), [0] + [1]*12 + [2]*12 + [3])

    def test_stale_after_split(self):
        with open_database(self.path, today=self.today) as db, db:
            db.execute("UPDATE settings SET plan_end_month='2027-12'")
        self.send("rule", day="1", weekend="previous", yen="100", since="2027-01")
        self.send("from", month="2027-06", day="10", weekend="none", yen="200")
        with open_database(self.path, today=self.today) as db, db:
            db.executemany("""INSERT INTO flows(kind,item_id,account_id,forecast_on,forecast_yen,origin,schedule_id,occurrence_key)
                              VALUES('expense',1,1,'2027-12-31',100,'recurring',?,'2028-01')""", [(1,), (2,)])
            set_months(db)
        horizon.extend(self.path, self.today)
        self.assertEqual([(r["schedule_id"], r["forecast_on"], r["forecast_yen"]) for r in self.snapshot()[0]
                          if r["occurrence_key"] == "2028-01"], [(2, "2028-01-10", 200)])

    def test_random_contracts_and_loose(self):
        import random
        rng = random.Random(360)
        loose = [(None, None, f"2027-{m:02}-17", 500) for m in rng.sample(range(1, 13), 4)]
        self.loose(row[2] for row in loose)
        model = {}
        rules = {}
        for step in range(10):
            owner = step+1 if step < 2 else rng.choice([1, 2])
            day, weekend = rng.choice([(1, "previous"), (31, "next"), (2, "previous")])
            yen = rng.randrange(1, 500)
            rule = Recurrence(1, 1, date(2027, 1, 1), None, "monthly", date(2000, 1, day),
                              "anchor", weekend, yen, 0)
            self.listing("new" if step < 2 else "revise", None if step < 2 else owner, rule)
            rules[owner] = day, weekend, yen
            if step == 5:
                horizon.extend(self.path, date(2027, 1, 1))
            for i, (d, w, amount) in rules.items():
                for y in range(2027, 2029 + (step >= 5)):
                    for m in range(1, 13):
                        model[i, f"{y}-{m:02}"] = str(payment(y, m, d, w)), amount
            self.assertCountEqual([(r["schedule_id"], r["occurrence_key"], r["forecast_on"], r["forecast_yen"])
                                   for r in self.snapshot()[0]], loose + [(*k, *v) for k, v in model.items()])

    def test_only_changed_contract_loses_early_january(self):
        with open_database(self.path, today=self.today) as db, db:
            db.execute("UPDATE settings SET plan_end_month='2027-12'")
        rule = Recurrence(1, 1, date(2027, 1, 1), None, "monthly", date(2000, 1, 1),
                          "anchor", "previous", 100, 0)
        for _ in range(2):
            self.listing("new", None, rule)
        with open_database(self.path, today=self.today) as db, db:
            db.executemany("""INSERT INTO flows(kind,item_id,account_id,forecast_on,forecast_yen,origin,schedule_id,occurrence_key)
                              VALUES('expense',1,1,'2027-12-31',100,'recurring',?,'2028-01')""", [(1,), (2,)])
            set_months(db)
        before = self.snapshot()
        self.listing("revise", 1, replace(rule, amount_yen=200))
        self.assertEqual([r for r in self.snapshot()[0] if r["occurrence_key"] == "2028-01"],
                         [before[0][-1]])
        self.send("undo")
        self.assertEqual(self.snapshot(), before)

    def test_protected_january(self):
        with open_database(self.path, today=self.today) as db, db:
            db.execute("UPDATE settings SET plan_end_month='2027-12'")
            for i in range(1, 4):
                db.execute("""INSERT INTO recurrences(id,item_id,account_id,start_on,cadence,anchor_on,
                              day_rule,weekend,amount_yen) VALUES (?,1,1,'2028-01-01','monthly','2028-01-10',
                              'anchor','none',100)""", (i,))
                db.execute("""INSERT INTO flows(kind,item_id,account_id,forecast_on,forecast_yen,origin,schedule_id,
                              occurrence_key,forecast_edited,visibility) VALUES('expense',1,1,'2027-12-31',700,
                              'recurring',?,'2028-01',?,?)""", (i, int(i == 1), "excluded" if i == 2 else "visible"))
                set_months(db)
            db.execute("UPDATE flows SET actual_state='confirmed',actual_on='2026-12-27',actual_yen=700 WHERE schedule_id=3")
        before = self.snapshot()[0]
        horizon.extend(self.path, self.today)
        self.assertEqual([r for r in self.snapshot()[0] if r["occurrence_key"] == "2028-01"], before)

    def test_a_month_that_was_left_alone_stays_when_a_year_is_added(self):
        """An extra row by hand next to the payment of the month: the change leaves both, and so does the new year."""
        for by_hand in ("2027-08-20", "2027-08-05"):  # Entered after or before the payment of the month.
            with self.subTest(by_hand):
                path = self.path.with_name(by_hand)
                with open_database(path, today=self.today) as db, db:
                    db.execute("""INSERT INTO accounts(id,code,name,active_from,planning,opening_on,opening_yen)
                                  VALUES(1,'a','架空甲','2020-01-01',1,'2026-12-01',9000000)""")
                    db.execute("INSERT INTO items(id,code,name,kind,active_from) VALUES(1,'i','架空','expense','2020-01-01')")
                    db.execute("UPDATE settings SET plan_end_month='2028-12'")
                    db.execute("""INSERT INTO recurrences(id,item_id,account_id,start_on,cadence,anchor_on,day_rule,weekend,
                                  amount_yen) VALUES(1,1,1,'2027-01-01','monthly','2027-01-10','anchor','none',100)""")
                    add = "INSERT INTO flows(kind,item_id,account_id,forecast_on,forecast_yen,origin,schedule_id,occurrence_key) VALUES('expense',1,1,?,?,?,?,?)"
                    if by_hand < "2027-08-10":
                        db.execute(add, (by_hand, 777, "manual", None, None))
                        set_months(db)
                    for year in (2027, 2028):
                        for month in range(1, 13):
                            db.execute(add, (f"{year}-{month:02}-10", 100, "recurring", 1, f"{year}-{month:02}"))
                            set_months(db)
                    if by_hand > "2027-08-10":
                        db.execute(add, (by_hand, 777, "manual", None, None))
                        set_months(db)
                self.path, before = path, self.path
                try:
                    self.send("from", month="2027-05", day="10", weekend="none", yen="200")
                    horizon.extend(path, date(2027, 1, 1))
                    rows = [(r["forecast_on"], r["forecast_yen"]) for r in self.snapshot()[0] if r["visibility"] == "visible"]
                finally:
                    self.path = before
                self.assertEqual(sorted(r for r in rows if r[0][:7] == "2027-08"), sorted([(by_hand, 777), ("2027-08-10", 100)]))
                self.assertEqual(len(rows), 37)

    def test_a_rule_taken_up_again_inside_a_month(self):
        """The payment of this month passed while the rule had ended. The others go on, and so does the new year."""
        self.send("rule", day="2", weekend="none", yen="100", since="2027-01")
        rule = load_planner_data(self.path, today=self.today).recurrences[1][0]
        self.listing("end", 1, replace(rule, end_on=date(2027, 1, 31)))
        self.today = date(2027, 2, 10)
        self.listing("revise", 1, replace(rule, anchor_on=date(2000, 1, 20)))
        horizon.extend(self.path, date(2027, 2, 10))
        rows = [r["forecast_on"] for r in self.snapshot()[0] if r["visibility"] == "visible"]
        self.assertEqual(rows, ["2027-01-02", *(f"{y}-{m:02}-20" for y in (2027, 2028, 2029) for m in range(1, 13)
                                                if (y, m) > (2027, 2))])

    def test_an_amount_for_each_month_while_the_weekend_payment_waits(self):
        """2 January 2027 is a Saturday: the payment of the month is still to come on Monday."""
        self.send("rule", day="2", weekend="next", yen="100", since="2027-01")
        before = [(r["forecast_on"], r["forecast_yen"]) for r in self.snapshot()[0] if r["visibility"] == "visible"]
        self.today = date(2027, 1, 2)
        self.send("irregular")
        self.assertEqual([(r["forecast_on"], r["forecast_yen"]) for r in self.snapshot()[0]
                          if r["visibility"] == "visible"], before)
        horizon.extend(self.path, self.today)
        after = [(r["forecast_on"], r["forecast_yen"]) for r in self.snapshot()[0] if r["visibility"] == "visible"]
        self.assertEqual(after[:len(before)], before)

    def test_a_deleted_item_does_not_go_on(self):
        self.send("rule", day="10", weekend="none", yen="100", since="2027-01")
        self.today = date(2027, 2, 15)
        self.send("clear")
        self.send("delete")
        before = self.snapshot()
        self.assertEqual([r["forecast_on"] for r in before[0] if r["visibility"] == "visible"], ["2027-01-10", "2027-02-10"])
        horizon.extend(self.path, date(2027, 2, 15))
        horizon.extend(self.path, date(2028, 2, 15))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(web_items.view(self.path, date(2028, 2, 15))["columns"][0]["state"], "ended")

    def test_weekend_rows_after_upgrade(self):
        from shutil import copyfile
        self.send("rule", day="end", weekend="next", yen="100", since="2027-01")
        with open_database(self.path, today=self.today) as db, db:
            for row, key in db.execute("SELECT id, occurrence_key FROM flows WHERE occurrence_key IS NOT NULL").fetchall():
                y, m = map(int, key.split("-"))
                on = date(y + m // 12, m % 12 + 1, 1) - timedelta(days=1)
                while on.weekday() >= 5:
                    on += timedelta(days=1)
                db.execute("UPDATE flows SET forecast_on=? WHERE id=?", (str(on), row))
        before = self.snapshot()
        for step in (True, False):
            copy = self.path.with_name(f"growth-{step}.sqlite")
            copyfile(self.path, copy)
            if step:
                horizon.extend(copy, self.today)
            horizon.extend(copy, date(2027, 12, 28))
            with open_database(copy, today=self.today) as db:
                paid = db.execute("SELECT occurrence_key, forecast_on FROM flows WHERE schedule_id IS NOT NULL "
                                  "ORDER BY occurrence_key").fetchall()
            self.assertEqual([key for key, _ in paid], [f"{y}-{m:02}" for y in range(2027, 2031) for m in range(1, 13)])
            if step:
                first = paid
            else:
                self.assertEqual(paid, first)
        for action, fields in (("stop", dict(since="2028-01")), ("irregular", {}),
                               ("from", dict(month="2027-12", day="1", weekend="previous", yen="200"))):
            self.send(action, **fields)
            columns = web_items.view(self.path, self.today)["columns"]
            for rows in columns[0]["months"].values():
                self.assertLessEqual(len([r for r in rows if not r["off"]]), 1)
            self.send("undo")
            self.assertEqual(self.snapshot(), before)
        self.send("clear")
        self.send("delete")
        self.assertEqual(self.snapshot(), [[], []])
        self.send("undo")
        self.send("rule", day="end", weekend="next", yen="100", since="2027-01")
        self.assertEqual(len([r for r in self.snapshot()[0] if r["visibility"] == "visible"]), 24)

    def test_some_months(self):
        for spec in ("+1:20,2:30,12:40", "=2:30"):
            for day, way in ((31, "next"), (1, "previous"), (31, "none")):
                rule = Recurrence(1, 1, date(2027, 1, 1), None, "monthly", date(2000, 1, day),
                                  "anchor", way, 100, 0, spec)
                data = replace(self.data, recurrences={1: (rule, 1)}, plan_end=date(2026, 12, 31))
                changes, _ = horizon.growth(data, date(2028, 12, 31), lambda rows: False)
                got = [(c.values["occurrence_key"], c.values["forecast_on"], c.values["forecast_yen"])
                       for c in changes if c.table == "flows"]
                expected = [(f"{y}-{m:02}", payment(y, m, day, way),
                             30 if spec.startswith("=") else 100 + {1:20, 2:30, 12:40}.get(m, 0))
                            for y in (2027, 2028) for m in range(1, 13) if spec.startswith("+") or m == 2]
                self.assertEqual(got, expected)

    def test_month_edits(self):
        fields = dict(day="10", weekend="none", yen="100", since="2027-01")
        self.send("rule", **fields, mode="+", m1="20", m7="30")
        before = self.snapshot()
        self.assertEqual(before[0][0]["forecast_yen"], 120)
        change = dict(month="2027-07", day="10", weekend="none", yen="50")
        from planner.store import StoreError
        with self.assertRaises(StoreError):
            self.send("from", **change)
        self.send("from", **change, part="extra")
        self.assertEqual(self.snapshot()[0][6]["forecast_yen"], 150)
        self.send("undo")
        self.assertEqual(self.snapshot(), before)
        self.send("rule", **fields, mode="=", m7="70")
        self.assertEqual([r["forecast_yen"] for r in self.snapshot()[0] if r["visibility"] == "visible"], [70, 70])
        self.send("undo")
        self.assertEqual(self.snapshot(), before)
        self.send("rule", **fields, mode="+", m1="0", m7="")
        self.assertEqual(self.snapshot()[1][0]["months"], "")

    def test_loosen_around_nominal_day(self):
        for day in (1, 2, 3):
            with self.subTest(day=day):
                self.setUp()
                self.send("rule", day="2", weekend="next", yen="100", since="2027-01")
                self.today = date(2027, 1, day)
                self.send("irregular")
                self.assertLess(self.snapshot()[1][0]["end_on"], "2027-01-02")
                horizon.extend(self.path, self.today)
                rows = [r for r in self.snapshot()[0] if r["month"] == "2027-01" and r["visibility"] == "visible"]
                self.assertEqual([(r["forecast_on"], r["forecast_yen"]) for r in rows], [("2027-01-04", 100)])

    def test_inherit_last_month(self):
        self.loose([date(2027, 1, 10)])
        self.send("rule", since="2027-07", day="end", weekend="none", yen="100")
        self.send("stop", since="2027-07")
        self.send("from", month="2027-05", day="end", weekend="none", yen="200")
        self.assertEqual([r["forecast_on"] for r in self.snapshot()[0] if r["visibility"] == "visible"],
                         ["2027-01-10", "2027-05-31", "2027-06-30"])

    def test_december_and_independent_balance(self):
        from collections import Counter
        from shutil import copyfile
        from planner import calculate

        self.send("rule", day="end", weekend="next", yen="100", since="2027-01")
        for steps in (False, True):
            path = self.path.with_name(f"plan-{steps}")
            copyfile(self.path, path)
            if steps:
                horizon.extend(path, date(2027, 1, 4))
            horizon.extend(path, date(2027, 12, 28))
            data = load_planner_data(path, today=self.today)
            rows = [r for r in data.flows if r.visibility == "visible"]
            expected = {f"{year}-{m:02}": payment(year, m, 31, "next")
                        for year in range(2027, 2031) for m in range(1, 13)}
            self.assertEqual(Counter(r.month for r in rows), Counter(expected.keys()))
            self.assertEqual({r.month: r.forecast_on for r in rows}, expected)
            self.assertEqual(expected["2028-12"], date(2029, 1, 4))
            plan = calculate(data.accounts, data.flows, data.adjustments, today=self.today,
                             display_start=self.today, plan_end=date(2031, 1, 10))
            for day, cells in plan.cells.items():
                self.assertEqual(cells[1].balance.yen, 9000000 - 100 * sum(on <= day for on in expected.values()))

    def test_random_month_and_date_edits(self):
        import random
        from planner import calculate
        from planner.store import Change, save_operation

        rng = random.Random(51)
        self.loose([date(2027, m, 10) for m in range(1, 12)])

        def balances():
            data = load_planner_data(self.path, today=self.today)
            return calculate(data.accounts, data.flows, data.adjustments, today=self.today,
                             display_start=self.today, plan_end=data.plan_end).cells

        for number in rng.sample(range(1, 12), 11):
            key = f"2027-{number:02}"
            moved = date(2027, number + 1, 4)
            self.send("plan", id=str(number), day=str(moved), yen="500")
            before = balances()
            data = load_planner_data(self.path, today=self.today)
            flow = next(f for f in data.flows if f.id == number)
            self.assertEqual(flow.month, key)
            save_operation("row-plan", [Change("flows", dict(month=str(moved)[:7]), number, data.flow_metadata[number][0])],
                           path=self.path, today=self.today)
            self.assertEqual(before, balances())
            self.send("undo")
            self.assertEqual(self.snapshot()[0][number-1]["month"], key)
            for fields in (dict(actual_on=moved, actual_state="confirmed", actual_yen=500),
                           dict(actual_on=None, actual_state="pending", actual_yen=None)):
                row = load_planner_data(self.path, today=moved)
                save_operation("row-actual", [Change("flows", fields, number, row.flow_metadata[number][0])],
                               path=self.path, today=moved)
                self.assertEqual(self.snapshot()[0][number-1]["month"], key)

            before_rows = self.snapshot()
            args = dict(month=key, day="15", weekend="none", yen="700", align="1")
            preview = self.send("check", then="from", **args)
            self.assertEqual(self.snapshot(), before_rows)
            self.send("from", **args)
            changed = [r for r in self.snapshot()[0] if r["forecast_yen"] == 700]
            self.assertIn(f"{len(changed)}か月分が変わります", str(preview))
            self.assertEqual(sorted(r["month"] for r in changed),
                             [f"{2027+i//12}-{i%12+1:02}" for i in range(number-1, 24)])
            self.send("undo")
            self.assertEqual(self.snapshot(), before_rows)

    def test_only_visible_payments_count(self):
        self.send("rule", since="2027-01", day="10", weekend="none", yen="100")
        self.send("irregular")
        row = next(r for r in self.snapshot()[0] if r["month"] == "2027-04")
        self.send("exclude", id=str(row["id"]))
        self.send("plan", day="2027-04-12", yen="120", kind="expense", item_id="1", account_id="1")
        self.send("rule", since="2027-01", day="10", weekend="none", yen="200")
        self.send("from", month="2027-03", day="11", weekend="none", yen="300")
        paid = [r for r in self.snapshot()[0] if r["month"] == "2027-04" and r["visibility"] == "visible"]
        self.assertEqual([(r["forecast_on"], r["forecast_yen"]) for r in paid], [("2027-04-11", 300)])

    def test_extra_payment_and_alignment(self):
        self.send("rule", since="2027-01", day="10", weekend="none", yen="100")
        self.send("plan", day="2027-04-12", yen="120", kind="expense", item_id="1", account_id="1")
        for fields in (dict(month="2027-01"), dict(month="2027-03")):
            args = dict(**fields, day="15", weekend="none", yen="300", align="1")
            preview = self.send("check", then="from", **args)
            self.assertIn("2027年4月は2件以上あるので変えません", str(preview))
            self.send("from", **args)
        horizon.extend(self.path, date(2027, 12, 28))
        rows = [r for r in self.snapshot()[0] if r["month"] == "2027-04"]
        self.assertEqual([r["forecast_yen"] for r in rows if r["visibility"] == "visible"], [100, 120])
        self.assertEqual(sum(r["visibility"] == "excluded" and r["schedule_id"] == 2 for r in rows), 1)

    def test_yearly_revision_only_changes_future_months(self):
        rule = Recurrence(1, 1, date(2026, 12, 1), None, "yearly", date(2000, 12, 30), "anchor", "none", 100, 0)
        self.listing("new", None, rule)
        self.today = date(2027, 1, 1)
        self.send("exclude", id="2")
        self.listing("revise", 1, replace(rule, anchor_on=date(2000, 11, 30)))
        self.assertEqual([r["month"] for r in self.snapshot()[0]], ["2026-12", "2027-12", "2028-11"])

    def test_manual_month_and_adjustment(self):
        self.send("plan", day="2027-01-04", month="2026-12", yen="120", kind="expense", item_id="1", account_id="1")
        self.send("plan", id="1", day="2027-02-04", yen="130")
        self.assertEqual(self.snapshot()[0][0]["month"], "2026-12")
        self.send("undo")
        self.assertEqual(self.snapshot()[0][0]["forecast_on"], "2027-01-04")
        self.loose([date(2027, 10, 31), date(2027, 11, 30), date(2027, 12, 31)])
        preview = self.send("check", then="adjust")
        self.assertEqual(preview["count"], 2)
        self.send("adjust")
        rows, rules = self.snapshot()
        self.assertFalse(rules)
        self.assertEqual((rows[-1]["month"], rows[-1]["forecast_on"]), ("2027-12", "2028-01-04"))

    def test_split_before_two_payments(self):
        from planner.recurrences import discrepancies
        self.send("rule", since="2027-01", day="10", weekend="none", yen="100")
        self.send("plan", day="2027-04-12", yen="120", kind="expense", item_id="1", account_id="1")
        self.send("from", month="2027-03", day="15", weekend="none", yen="300")
        data = load_planner_data(self.path, today=self.today)
        self.assertFalse(discrepancies(data, self.today, {(1, 1)}))

    def test_loosen_keeps_manual_and_holiday_dates(self):
        self.send("rule", since="2027-01", day="end", weekend="next", yen="100")
        for key, on in (("2027-03", "2027-04-02"), ("2027-12", "2028-01-04")):
            row = next(r for r in self.snapshot()[0] if r["month"] == key)
            self.send("plan", id=str(row["id"]), day=on, yen="777")
        self.send("irregular")
        for action in ("irregular", "rule"):
            if action == "rule":
                self.send("rule", since="2027-01", day="15", weekend="none", yen="300")
            rows = [r for r in self.snapshot()[0] if r["forecast_yen"] == 777]
            self.assertEqual([(r["month"], r["forecast_on"]) for r in rows],
                             [("2027-03", "2027-04-02"), ("2027-12", "2028-01-04")])
