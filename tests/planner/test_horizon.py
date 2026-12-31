"""The years shown, and what is added when a new one comes."""

from collections import Counter
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import random
import re
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx

from tests.planner.flow_fixture import set_months
from planner import backup, horizon, years
from planner.compat import TOKYO
from planner.db import DatabaseError, open_database
from planner.loading import load_planner_data, whole
from planner.recurrences import occurrences
from planner.store import Change, NoUndo, StoreError, latest_undo, save_operation, undo_operation
from planner.web import create_app
from planner.web_items import _columns
from planner.web_undo import history_context
from tests.planner.test_new_year import shut
from tests.planner.test_web_edit import hidden_fields

TODAY = date(2026, 12, 28)
KINDS = {"給与": "income"}


class Horizon(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.root / "test.sqlite"
        with open_database(self.db, today=TODAY) as db, db:  # The plan ends in December 2028.
            for i in (1, 2):
                db.execute("""INSERT INTO accounts(id,code,name,active_from,planning,opening_on,opening_yen)
                              VALUES (?,?,?,'2026-01-01',1,'2026-12-01',1000000)""", (i, f"a{i}", f"架空{i}"))
        self.items = {}

    def sql(self, text, *values):
        with open_database(self.db, today=TODAY) as db, db:
            result = db.execute(text, values).fetchall()
            if text.startswith("INSERT INTO flows"):
                set_months(db)
            return result

    def item(self, name, end=None):
        if name not in self.items:
            self.items[name] = len(self.items) + 1
            self.sql("INSERT INTO items(id,code,name,kind,active_from,active_to) VALUES (?,?,?,?,'2026-01-01',?)",
                     self.items[name], name, name, KINDS.get(name, "expense"), end)
        return self.items[name]

    def rows(self, name, months, day=10, yen=5000, *, visibility="visible", edited=0, origin="manual"):
        item, kind = self.item(name), KINDS.get(name, "expense")
        for month in months:
            self.sql("""INSERT INTO flows(kind,item_id,account_id,forecast_on,forecast_yen,origin,visibility,forecast_edited)
                        VALUES (?,?,1,?,?,?,?,?)""", kind, item, f"{month}-{day:02}", yen, origin, visibility, edited)

    def rule(self, name, *, end=None, yen=8000, cadence="monthly", anchor="2027-01-25", weekend="none", through="2028-12"):
        item, kind = self.item(name), KINDS.get(name, "expense")
        self.sql("""INSERT INTO recurrences(item_id,account_id,start_on,end_on,cadence,anchor_on,day_rule,weekend,amount_yen,payday)
                    VALUES (?,1,'2027-01-01',?,?,?,'anchor',?,?,0)""", item, end, cadence, anchor, weekend, yen)
        id_ = self.sql("SELECT max(id) FROM recurrences")[0][0]
        data = whole(load_planner_data(self.db, today=TODAY))
        for key, on in occurrences(data.recurrences[id_][0], data.plan_end):
            self.sql("""INSERT INTO flows(kind,item_id,account_id,forecast_on,forecast_yen,origin,schedule_id,occurrence_key)
                        VALUES (?,?,1,?,?,'recurring',?,?)""", kind, item, str(on), yen, id_, key)
        return id_

    def year(self, number, months=range(1, 13)):
        return [f"{number}-{month:02}" for month in months]

    def grow(self, day=TODAY):
        horizon.extend(self.db, day)

    def paid(self, name, number):
        return [(str(row.forecast_on), row.forecast_yen) for row in load_planner_data(self.db).flows
                if load_planner_data(self.db).flow_item_ids.get(row.id) == self.items[name]
                and row.visibility == "visible" and row.forecast_on.year == number]

    def shown(self, name, number, day=TODAY):
        """What the page says for each month: an amount, 未定, or －."""
        column, = [c for c in _columns(load_planner_data(self.db, today=day), day)[0] if c["name"] == name]
        return ["未定" if month in column["unset"] else
                "/".join(e["yen"] for e in column["months"].get(month, ()) if not e["off"]) or "－"
                for month in self.year(number)]

    def dump(self):
        with open_database(self.db, today=TODAY) as db:
            return {table: db.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
                    for table in ("flows", "recurrences", "items", "accounts", "balance_adjustments")}


class Shown(Horizon):
    def test_the_end_moves_with_the_half_of_the_year(self):
        for day, end in (("2026-12-28", 2029), ("2026-12-31", 2029), ("2027-01-01", 2029), ("2027-06-30", 2029),
                         ("2027-07-01", 2030), ("2028-02-29", 2030), ("2028-07-01", 2031)):
            self.assertEqual(years.shown_end(3, date.fromisoformat(day)), date(end, 12, 31), day)
        self.assertEqual(years.shown_end(1, date(2027, 6, 30)), date(2027, 12, 31))
        self.assertEqual(years.shown_end(1, date(2027, 7, 1)), date(2028, 12, 31))

    def test_a_missing_or_broken_file_means_three_years(self):
        file = self.root / "test.sqlite.view.json"
        self.assertEqual(years.read(self.db), (3, ""))
        for text in ("", "{", "[]", "3", '{"years":0,"seen":""}', '{"years":11,"seen":""}', '{"years":true,"seen":""}',
                     '{"years":"5","seen":""}', '{"years":5}', "[" * 900):
            file.write_text(text, encoding="utf-8")
            self.assertEqual(years.read(self.db), (3, ""), text[:20])
        file.write_bytes(b"\xff\xfe")
        self.assertEqual(years.read(self.db), (3, ""))
        years.write(self.db, years=5)
        years.write(self.db, seen="x")
        self.assertEqual(years.read(self.db), (5, "x"))

    def test_fewer_years_hide_and_keep_everything(self):
        self.rule("家賃")
        self.grow()
        before = self.dump()
        years.write(self.db, years=1)
        data = load_planner_data(self.db, today=TODAY)
        self.assertEqual((data.plan_end, whole(data).plan_end), (date(2027, 12, 31), date(2029, 12, 31)))
        self.assertIsNone(horizon.missing(self.db, TODAY))
        years.write(self.db, years=3)
        self.assertIsNone(horizon.missing(self.db, TODAY))
        self.grow()
        self.assertEqual(self.dump(), before)

    def test_a_year_that_could_not_be_added_is_not_shown_as_empty(self):
        self.rule("家賃")
        with patch.object(backup, "create", side_effect=DatabaseError("架空")), self.assertRaises(DatabaseError):
            self.grow()
        self.assertEqual(load_planner_data(self.db, today=TODAY).plan_end, date(2028, 12, 31))


class Added(Horizon):
    def test_new_negative_on_growth(self):
        self.rule("大きい支出", yen=41000, anchor="2027-01-31", weekend="previous")
        self.grow()
        self.assertIn("架空1", horizon.news(self.db)[0]["below"][0])

    def test_a_rule_goes_on_with_its_latest_amount_and_not_with_single_months(self):
        id_ = self.rule("家賃")
        self.sql("UPDATE recurrences SET amount_yen = 9000 WHERE id = ?", id_)
        self.sql("UPDATE flows SET forecast_yen = 9000 WHERE forecast_on >= '2028-07-01'")
        self.sql("UPDATE flows SET forecast_yen = 77, forecast_edited = 1 WHERE occurrence_key = '2028-11'")
        self.sql("UPDATE flows SET visibility = 'excluded' WHERE occurrence_key = '2028-12'")
        before = self.dump()
        self.grow()
        self.assertEqual(self.paid("家賃", 2029), [(f"{month}-25", 9000) for month in self.year(2029)])
        self.assertEqual(self.dump()["flows"][:len(before["flows"])], before["flows"])

    def test_the_last_payment_is_there_when_the_weekend_moves_it_over_the_new_end(self):
        """12月31日は休みで、払いは翌年1月4日に回る。どの年を最後に追加しても、12月分がちょうど1件ある。"""
        self.rule("家賃", anchor="2027-12-31", weekend="next")
        for last in range(2029, 2036):
            self.grow(date(last - 3, 7, 1))
            keys = [key for key, in self.sql("SELECT occurrence_key FROM flows ORDER BY occurrence_key")]
            self.assertEqual(keys, [month for year in range(2027, last + 1) for month in self.year(year)])
        self.assertEqual(self.sql("SELECT forecast_on FROM flows WHERE occurrence_key IN ('2028-12','2033-12','2034-12')"
                                  " ORDER BY forecast_on"), [("2029-01-04",), ("2034-01-04",), ("2035-01-04",)])

    def test_the_same_on_every_day_the_program_could_have_been_opened(self):
        self.rule("家賃")
        self.rows("電気", self.year(2028))
        self.rows("旅行", ["2028-05"])
        self.grow()
        first = self.dump()
        for day in (TODAY, date(2026, 12, 31), date(2027, 1, 1), date(2027, 6, 30)):
            self.assertIsNone(horizon.missing(self.db, day))
            self.grow(day)
        self.assertEqual(self.dump(), first)
        self.assertEqual(horizon.missing(self.db, date(2027, 7, 1))[0], "2030-12")
        self.grow(date(2027, 7, 1))
        self.assertIsNone(horizon.missing(self.db, date(2027, 7, 1)))
        self.assertEqual(self.paid("家賃", 2030), [(f"{month}-25", 8000) for month in self.year(2030)])
        # The clock of the PC goes back, and forward again.
        second = self.dump()
        self.assertIsNone(horizon.missing(self.db, TODAY))
        self.grow(TODAY)
        self.grow(date(2027, 7, 1))
        self.assertEqual(self.dump(), second)

    def test_two_years_at_once_are_the_same_as_one_after_the_other(self):
        def fill(self):
            self.rule("家賃", weekend="next", anchor="2027-01-31")
            self.rule("保険", cadence="yearly", anchor="2027-03-10")
            self.rule("終わる", end="2030-06-30")
            self.rows("電気", self.year(2028))
            self.rows("旅行", ["2028-05"])
            self.rows("やめた", self.year(2028), visibility="excluded", yen=0)
        other = type(self)("setUp")
        other.setUp()
        self.addCleanup(other.doCleanups)
        fill(self), fill(other)
        for day in (TODAY, date(2027, 7, 1), date(2028, 7, 1)):
            self.grow(day)
        other.grow(date(2028, 7, 1))
        for name in self.items:
            for number in (2029, 2030, 2031):
                self.assertEqual(self.paid(name, number), other.paid(name, number), (name, number))
                self.assertEqual(self.shown(name, number, date(2028, 7, 1)), other.shown(name, number, date(2028, 7, 1)))
        self.assertEqual(self.shown("終わる", 2030, date(2028, 7, 1)), ["8000"] * 6 + ["－"] * 6)
        self.assertEqual(self.shown("終わる", 2031, date(2028, 7, 1)), ["－"] * 12)

    def test_unopened_for_years_the_days_gone_by_wait_for_the_user(self):
        self.rule("家賃")
        self.grow(date(2031, 8, 5))
        self.assertEqual(len(self.paid("家賃", 2030)), 12)
        self.assertEqual(load_planner_data(self.db, today=date(2031, 8, 5)).plan_end, date(2034, 12, 31))

    def test_the_weekend_neither_drops_nor_doubles_a_payment_between_the_years(self):
        self.rule("後", weekend="next", anchor="2027-01-31")     # December 31 is closed: paid on 2029-01-04.
        self.rule("前", weekend="previous", anchor="2027-01-01")
        for day in (TODAY, date(2027, 7, 1), date(2028, 7, 1)):
            self.grow(day)
        for name in ("後", "前"):
            keys = [key for key, in self.sql("""SELECT occurrence_key FROM flows WHERE item_id = ? ORDER BY 1""", self.items[name])]
            self.assertEqual(len(keys), len(set(keys)))
            wanted = [month for number in range(2027, 2032) for month in self.year(number)]
            self.assertEqual([key for key in keys if key in wanted], wanted)

    def test_the_last_payment_of_an_ended_rule_that_falls_into_the_new_year(self):
        """12/31 で終わる決まりの最後の払いが、休みで翌年の1月に回る（2028-12-31 → 2029-01-04）。"""
        for cadence, anchor in (("yearly", "2027-12-31"), ("monthly", "2027-01-31")):
            self.rule(cadence, cadence=cadence, anchor=anchor, end="2028-12-31", weekend="next")
        self.grow()
        for name in ("yearly", "monthly"):
            self.assertEqual(self.paid(name, 2029), [("2029-01-04", 8000)], name)
            self.assertEqual((self.shown(name, 2028)[-1], self.shown(name, 2029)), ("8000", ["－"] * 12), name)
        self.grow(date(2028, 7, 1))
        self.assertEqual([self.paid(name, 2030) for name in ("yearly", "monthly")], [[], []])

    def test_leap_day(self):
        self.rule("末", anchor="2027-01-30")
        self.grow(date(2029, 7, 1))
        self.assertIn(("2029-02-28", 8000), self.paid("末", 2029))
        self.assertIn(("2032-02-29", 8000), self.paid("末", 2032))

    def test_the_last_year_alone_shows_a_fixed_amount(self):
        self.rows("電気", self.year(2027), yen=1)
        self.rows("電気", self.year(2028), yen=700)
        before = self.dump()
        self.grow()
        self.assertEqual(self.paid("電気", 2029), [(f"{month}-10", 700) for month in self.year(2029)])
        self.assertEqual(self.dump()["flows"][:len(before["flows"])], before["flows"])
        (start, end, yen), = self.sql("SELECT start_on, end_on, amount_yen FROM recurrences")
        self.assertEqual((start, end, yen), ("2029-01-01", None, 700))

    def test_what_differs_or_is_unclear_waits(self):
        self.rows("別の額", self.year(2028, range(1, 12)))
        self.rows("別の額", ["2028-12"], yen=6000)
        self.rows("別の日", self.year(2028, range(1, 12)))
        self.rows("別の日", ["2028-12"], day=11)
        self.rows("抜け", self.year(2028, [m for m in range(1, 13) if m != 6]))
        self.rows("年1回", ["2028-05"])
        self.rows("手で直した", self.year(2028, range(1, 12)))
        self.rows("手で直した", ["2028-12"], edited=1)
        self.rows("途中まで", self.year(2028, range(1, 7)))
        self.rows("途中から使わない", self.year(2028, range(1, 7)))
        self.rows("途中から使わない", self.year(2028, range(7, 13)), visibility="excluded", yen=0)
        self.rows("ない年", self.year(2027))
        self.grow()
        for name in self.items:
            self.assertEqual(self.shown(name, 2029), ["未定"] * 12, name)
        self.assertEqual(self.sql("SELECT count(*) FROM recurrences"), [(0,)])

    def test_what_was_stopped_does_not_come_back(self):
        self.rule("止めた決まり", end="2028-05-31")
        self.sql("DELETE FROM flows WHERE forecast_on > '2028-05-31'")
        self.rows("1年使わない", self.year(2028), visibility="excluded", yen=0)
        self.rows("止めた", self.year(2028))
        with open_database(self.db, today=TODAY) as db:
            later = db.execute("SELECT id, version FROM flows WHERE item_id = ? AND forecast_on >= '2028-08-01'",
                               (self.items["止めた"],)).fetchall()
        save_operation("recurrence-end", [Change("flows", {"visibility": "excluded"}, *row) for row in later],
                       path=self.db, today=TODAY)
        self.item("終了した項目", end="2028-12-31")
        self.rows("終了した項目", self.year(2028))
        self.grow()
        for name in self.items:
            self.assertEqual(self.shown(name, 2029), ["－"] * 12, name)

    def test_the_user_chose_an_amount_for_each_month(self):
        """決まりをやめて「毎回違う」にした項目は、同じ額が並んでいても続けない。"""
        self.rule("毎回違う", end="2027-01-31")
        self.sql("DELETE FROM flows")
        self.rows("毎回違う", self.year(2027) + self.year(2028), origin="manual")
        self.grow()
        self.assertEqual(self.shown("毎回違う", 2029), ["未定"] * 12)

    def move(self, on, yen=100, *, of=1, to=2, visibility="visible"):
        self.sql("""INSERT INTO flows(kind,account_id,to_account_id,forecast_on,forecast_yen,origin,visibility)
                    VALUES ('transfer',?,?,?,?,'manual',?)""", of, to, on, yen, visibility)

    def moves(self, after="2028-12-31"):
        return self.sql("""SELECT forecast_on, account_id, to_account_id, forecast_yen FROM flows
                           WHERE kind = 'transfer' AND visibility = 'visible' AND forecast_on > ? ORDER BY 1, 2, 4""", after)

    def test_transfers_go_on_as_in_the_last_year(self):
        for month in self.year(2027):
            self.move(f"{month}-20", 9)  # Not of the last year.
        for month in self.year(2028, range(1, 12)):
            self.move(f"{month}-20", int(month[-2:]))
        self.move("2028-02-29", 500)
        self.move("2028-05-05", 70, of=2, to=1), self.move("2028-05-05", 70, of=2, to=1)  # Twice on one day.
        self.move("2028-06-01", 1, visibility="excluded")
        before = self.dump()["flows"]
        self.grow()
        wanted = sorted([(f"2029-{m:02}-20", 1, 2, m) for m in range(1, 12)] + [
            ("2029-02-28", 1, 2, 500), ("2029-05-05", 2, 1, 70), ("2029-05-05", 2, 1, 70)])
        self.assertEqual(self.moves(), wanted)
        self.assertEqual(self.dump()["flows"][:len(before)], before)
        note, = horizon.news(self.db)
        self.assertEqual((note["moves"], note["left"]), (14, 0))

    def test_a_transfer_that_did_not_happen_does_not_go_on(self):
        for day in (1, 2, 3):
            self.move(f"2028-07-0{day}", day)
        data = load_planner_data(self.db)
        states = ("pending", "confirmed", "none")
        data = replace(data, flows=tuple(replace(row, actual_state=state, actual_on=row.forecast_on, actual_yen=99)
                                         for row, state in zip(data.flows, states)))
        changes, left = horizon.transfers(data, date(2029, 12, 31))
        self.assertEqual(([(str(c.values["forecast_on"]), c.values["forecast_yen"]) for c in changes], left),
                         ([("2029-07-01", 1), ("2029-07-02", 2)], 0))

    def test_several_years_of_transfers_do_not_multiply(self):
        def fill(self):
            for on in ("2028-01-31", "2028-02-29", "2028-02-28", "2028-12-31"):
                self.move(on)
        other = type(self)("setUp")
        other.setUp()
        self.addCleanup(other.doCleanups)
        fill(self), fill(other)
        for day in (TODAY, date(2027, 7, 1), date(2028, 7, 1), date(2029, 7, 1)):
            self.grow(day)
        other.grow(date(2029, 7, 1))
        self.assertEqual(self.moves(), other.moves())
        self.assertEqual([on for on, *_ in self.moves("2031-12-31")],
                         ["2032-01-31", "2032-02-28", "2032-02-28", "2032-12-31"])

    def test_transfers_of_an_account_that_ends(self):
        self.move("2028-03-01"), self.move("2028-09-01"), self.move("2028-10-01", of=2, to=1)
        self.sql("UPDATE accounts SET active_to = '2029-06-30' WHERE id = 2")
        self.grow()
        self.assertEqual([on for on, *_ in self.moves()], ["2029-03-01"])
        self.assertEqual(horizon.news(self.db)[0]["left"], 2)
        self.grow(date(2028, 7, 1))
        other = type(self)("setUp")
        other.setUp()
        self.addCleanup(other.doCleanups)
        other.move("2028-03-01"), other.move("2028-09-01"), other.move("2028-10-01", of=2, to=1)
        other.sql("UPDATE accounts SET active_to = '2029-06-30' WHERE id = 2")
        other.grow(date(2028, 7, 1))  # Several years at once tell the same number.
        self.assertEqual(sum(note["left"] for note in horizon.news(self.db)), 3)
        self.assertEqual(horizon.news(other.db)[0]["left"], 3)

    def test_years_already_filled_by_hand_are_not_doubled(self):
        self.rows("電気", self.year(2028) + ["2029-03"])
        self.grow()
        self.assertEqual(self.paid("電気", 2029), [("2029-03-10", 5000)])
        self.assertEqual(self.shown("電気", 2029).count("未定"), 11)

    def test_a_month_of_the_new_year_that_has_a_payment_by_hand_is_not_doubled(self):
        """12月に払う手入力の予定を「翌年1月分」にした後で、翌年を追加する。1月分は手で入れた1件だけ。"""
        self.rule("家賃", anchor="2027-12-31", weekend="next")
        self.sql("INSERT INTO flows(kind,item_id,account_id,forecast_on,forecast_yen) VALUES ('expense',?,1,'2028-12-20',700)", self.item("家賃"))
        self.sql("UPDATE flows SET month='2029-01' WHERE forecast_yen=700")
        self.sql("DELETE FROM last_edit")
        self.grow()
        shown = [month for month, in self.sql("SELECT month FROM flows WHERE visibility='visible' AND month>'2028-12' ORDER BY month")]
        self.assertEqual(shown, self.year(2029))
        self.assertEqual(self.sql("SELECT visibility FROM flows WHERE occurrence_key='2029-01'"), [("excluded",)])
        note, = horizon.news(self.db)
        self.assertEqual([names for names in note["hand"]], ["家賃（架空1）"])
        self.grow(date(2027, 7, 1))  # And it stays so in the next year.
        self.assertEqual(len(self.sql("SELECT 1 FROM flows WHERE visibility='visible' AND month='2029-01'")), 1)

    def test_accounts_and_items_that_end_within_the_year(self):
        self.rule("家賃")
        self.sql("UPDATE items SET active_to = '2029-04-30'")
        self.grow()
        self.assertEqual(len(self.paid("家賃", 2029)), 4)

    def test_nothing_is_added_without_accounts(self):
        self.sql("DELETE FROM accounts")
        self.assertIsNone(horizon.missing(self.db, TODAY))


class Edge(Horizon):
    """計画の終わりの前後の月：休みで動く向き × 登録済みの決まりの行 × 手で入れた行 × 年の追加のしかた。"""

    WAYS = {"previous": "2027-01-01", "next": "2027-01-31", "none": "2027-01-25"}
    LEFT = (None, "visible", "old amount", "retired", "excluded")
    HAND = (None, *((month, state) for month in ("2028-12", "2029-01", "2029-02") for state in ("visible", "excluded")))
    GROW = {"1回": (TODAY,), "2回": (TODAY, date(2027, 7, 1)), "2年まとめて": (date(2027, 7, 1),)}

    def visible(self):
        return self.sql("SELECT id, month, forecast_on, forecast_yen, memo FROM flows WHERE visibility='visible' ORDER BY id")

    def check(self, way, december=True):
        """december: 計画の最後の月の分が、前からあるか。休みで翌年へ動く分が未登録の場合もある。"""
        id_ = self.rule("家賃", anchor=self.WAYS[way], weekend=way)
        item = self.items["家賃"]
        rule = whole(load_planner_data(self.db, today=TODAY)).recurrences[id_][0]
        days = dict(occurrences(rule, date(2029, 3, 31)))
        on = days["2029-01"]
        if december and str(days["2028-12"]) > "2028-12-31":
            self.sql("""INSERT INTO flows(kind,item_id,account_id,forecast_on,forecast_yen,origin,schedule_id,occurrence_key,month)
                        VALUES ('expense',?,1,?,8000,'recurring',?,'2028-12','2028-12')""", item, str(days["2028-12"]), id_)
        self.sql("DELETE FROM flows WHERE occurrence_key > '2028-12'")
        base = self.db.read_bytes()
        for left in self.LEFT:
            for hand in self.HAND:
                for how, days in self.GROW.items():
                    with self.subTest(way=way, left=left, hand=hand, how=how):
                        self.db.write_bytes(base)
                        with open_database(self.db, today=TODAY) as db, db:
                            if left:
                                db.execute("""INSERT INTO flows(kind,item_id,account_id,forecast_on,forecast_yen,origin,schedule_id,
                                              occurrence_key,month,visibility) VALUES ('expense',?,1,?,?,'recurring',?,'2029-01','2029-01',?)""",
                                           (item, str(on), 1 if left == "old amount" else 8000, id_, "visible" if left == "old amount" else left))
                            if hand:
                                db.execute("""INSERT INTO flows(kind,item_id,account_id,forecast_on,forecast_yen,month,visibility,memo)
                                              VALUES ('expense',?,1,'2028-12-20',700,?,?,'手')""", (item, *hand))
                            db.execute("DELETE FROM last_edit")
                        before = self.visible()
                        for day in days:
                            self.grow(day)
                        after = self.visible()
                        self.assertLessEqual({row for row in before if row[3] != 1}, set(after))  # The new year brings the amount up to date.
                        old, new = (Counter(row[1] for row in rows) for rows in (before, after))
                        for month in self.year(2028):
                            self.assertEqual(new[month], old[month] or 1, month)
                        last = load_planner_data(self.db).plan_end.year
                        self.assertEqual(last, 2030 if len(days) > 1 or days[0] > TODAY else 2029)
                        for month in [m for y in range(2029, last + 1) for m in self.year(y)]:
                            taken_out = month == "2029-01" and left == "excluded"
                            self.assertEqual(new[month], old[month] or int(not taken_out), month)
                        note = horizon.news(self.db)[-1]
                        kept = hand and hand[1] == "visible" and (hand[0] > "2028-12" or not december)
                        self.assertEqual(note["hand"], ["家賃（架空1）"] if kept and not (
                            hand[0] == "2029-01" and left in ("visible", "old amount", "excluded")) else [])
                        grown = self.dump()["flows"]
                        row, version = self.sql("SELECT id, version FROM flows WHERE occurrence_key='2029-03'")[0]
                        save_operation("row-plan", [Change("flows", {"forecast_yen": 1}, row, version)], path=self.db, today=days[-1])
                        undo_operation(path=self.db, request_key=uuid4().hex, expected_day=days[-1], today=days[-1],
                                       expected_revision=load_planner_data(self.db).revision)
                        self.assertEqual([r[:3] for r in self.dump()["flows"]], [r[:3] for r in grown])
                        self.assertEqual(self.visible(), after)

    def test_a_holiday_moves_it_into_the_month_before(self):
        self.check("previous")

    def test_a_holiday_moves_it_into_the_month_after(self):
        self.check("next")

    def test_a_holiday_moves_it_into_the_month_after_and_the_last_month_is_missing(self):
        self.check("next", december=False)

    def test_no_move(self):
        self.check("none")


class Leftover(Horizon):
    """計画の終わりの次の月に登録済みの行。日付がいまの決まりの日（25日）と違う。"""

    def leave(self, *, day="2029-01-10", yen=8000, visibility="visible", edited=0, end=None, hand=False, start="2027-01-25"):
        id_ = self.rule("家賃", anchor=start)
        item = self.items["家賃"]
        self.sql("DELETE FROM flows WHERE occurrence_key > '2028-12'")
        self.sql("""INSERT INTO flows(kind,item_id,account_id,forecast_on,forecast_yen,origin,schedule_id,occurrence_key,visibility,forecast_edited,memo)
                    VALUES ('expense',?,1,?,?,'recurring',?,'2029-01',?,?,'残り')""", item, day, yen, id_, visibility, edited)
        if hand:
            self.sql("INSERT INTO flows(kind,item_id,account_id,forecast_on,forecast_yen) VALUES ('expense',?,1,'2029-01-13',700)", item)
        if end:
            self.sql(f"UPDATE {end} SET active_to='2029-01-20' WHERE id=1")
        self.sql("DELETE FROM last_edit")
        return self.sql("SELECT id FROM flows WHERE memo='残り'")[0][0]

    def row(self, id_):
        return self.sql("SELECT kind, item_id, account_id, forecast_on, forecast_yen, month, visibility, forecast_edited, version, memo FROM flows WHERE id=?", id_)

    def test_a_row_that_cannot_be_moved_stays_and_the_year_is_added(self):
        """終了日が間にある／その日が過ぎた／個別に変えた／なし。前からある行は、1つも変わらない。"""
        for end, today in ((None, date(2029, 1, 11)), ("items", TODAY), ("accounts", TODAY), ("items", date(2029, 1, 11))):
            for state in (dict(), dict(yen=1), dict(edited=1), dict(visibility="excluded")):
                for hand in (False, True):
                    with self.subTest(end=end, today=today, state=state, hand=hand):
                        self.setUp()
                        id_ = self.leave(end=end, hand=hand, **state)
                        with open_database(self.db, today=TODAY) as db:
                            before = db.execute("SELECT * FROM flows ORDER BY id").fetchall()
                        self.grow(today)
                        with open_database(self.db, today=TODAY) as db:
                            after = db.execute("SELECT * FROM flows ORDER BY id").fetchall()
                        self.assertEqual(after[:len(before)], before)
                        self.assertEqual(self.sql("SELECT count(*) FROM flows WHERE occurrence_key='2029-01'"), [(1,)])
                        self.assertEqual(self.sql("SELECT count(*) FROM flows WHERE occurrence_key='2029-02'"), [(int(not end),)])
                        self.assertTrue(self.row(id_))

    def test_a_row_that_can_be_moved_is_brought_up_to_date(self):
        for state in (dict(), dict(yen=1), dict(visibility="retired")):
            with self.subTest(state):
                self.setUp()
                id_ = self.leave(**state)
                self.grow()
                (*_, on, yen, month, visibility, edited, _, memo), = self.row(id_)
                self.assertEqual((on, yen, month, visibility, edited, memo), ("2029-01-25", 8000, "2029-01", "visible", 0, "残り"))

    def test_a_retired_row_comes_back_although_its_old_day_has_passed(self):
        """引っ込めた行の昔の日付が過ぎていても、1月分の払いは要る。手で入れた1月分があれば、入れずに知らせる。"""
        for today in (TODAY, date(2029, 1, 11), date(2029, 1, 26)):
            for end in (None, "items", "accounts"):
                for hand in (False, True):
                    with self.subTest(today=today, end=end, hand=hand):
                        self.setUp()
                        id_ = self.leave(visibility="retired", end=end, hand=hand)
                        self.grow(today)
                        (*_, on, yen, month, visibility, edited, _, memo), = self.row(id_)
                        want = ("2029-01-10", "retired") if end else ("2029-01-25", "excluded" if hand else "visible")
                        self.assertEqual((on, visibility, yen, month, edited, memo), (*want, 8000, "2029-01", 0, "残り"))
                        shown = self.sql("SELECT forecast_yen FROM flows WHERE month='2029-01' AND visibility='visible'")
                        self.assertEqual(shown, [(700,)] if hand else [] if end else [(8000,)])
                        self.assertEqual([name for note in horizon.news(self.db) for name in note["hand"]], ["家賃（架空1）"] if hand and not end else [])

    def test_a_retired_row_of_an_ended_rule_stays_when_its_day_has_passed(self):
        """終わった決まりの「終了」の行は、日付が過ぎたら、メモごとそのまま残す。払いは増えない。"""
        for today in (date(2029, 1, 10), date(2029, 1, 26)):
            for revised in (False, True):
                with self.subTest(today=today, revised=revised):
                    self.setUp()
                    id_ = self.leave(visibility="retired")
                    self.sql("UPDATE recurrences SET end_on='2028-12-31'")
                    if revised:
                        self.sql("""INSERT INTO recurrences(item_id,account_id,start_on,cadence,anchor_on,day_rule,weekend,amount_yen,payday)
                                    SELECT item_id,account_id,'2029-01-01',cadence,anchor_on,day_rule,weekend,9000,payday FROM recurrences""")
                        self.sql("DELETE FROM last_edit")
                    before = self.row(id_)
                    self.grow(today)
                    self.assertEqual(self.row(id_), before)
                    self.assertEqual(self.sql("SELECT forecast_yen FROM flows WHERE month='2029-01' AND visibility='visible'"),
                                     [(9000,)] if revised else [])

    def test_a_yearly_rule_moved_to_another_month_takes_its_retired_row_along(self):
        """毎年の決まりの月を変えた後、前の月の「終了」の行を使って払いを入れる。何月の分かも、いまの決まりの月になる。"""
        growth = horizon.growth
        for today in (TODAY, date(2029, 1, 26)):
            for wrong in (None, "2029-01", "2029-03"):
                with self.subTest(today=today, wrong=wrong):
                    self.setUp()
                    id_ = self.leave(visibility="retired")
                    with open_database(self.db, today=TODAY) as db, db:
                        db.execute("DELETE FROM flows WHERE schedule_id IS NOT NULL AND occurrence_key NOT IN ('2027-02', '2028-02', '2029-01')")
                        db.execute("UPDATE recurrences SET cadence='yearly', anchor_on='2027-02-25'")
                        db.execute("UPDATE flows SET occurrence_key=substr(occurrence_key, 1, 4) WHERE schedule_id IS NOT NULL")
                        db.execute("DELETE FROM last_edit")
                    before = self.dump()
                    if wrong:  # Only the month in which the rule pays is right.
                        def tampered(*a):
                            changes, told = growth(*a)
                            return [replace(c, values=dict(c.values, month=wrong)) if c.row_id == id_ else c for c in changes], told
                        with patch.object(horizon, "growth", tampered), self.assertRaises((StoreError, DatabaseError, ValueError)):
                            self.grow(today)
                        self.assertEqual(self.dump(), before)
                        continue
                    self.grow(today)
                    (*_, on, yen, month, visibility, edited, _, memo), = self.row(id_)
                    self.assertEqual((on, yen, month, visibility, edited, memo), ("2029-02-25", 8000, "2029-02", "visible", 0, "残り"))

    def test_nothing_that_should_not_change_can_change(self):
        """触らないはずの行の、行・日付・金額・口座・項目・何月の分・印のどれが変わっても、何も書かない。"""
        growth = horizon.growth
        wrong = dict(day=dict(forecast_on=date(2029, 1, 12)), right_day=dict(forecast_on=date(2029, 1, 25)), yen=dict(forecast_yen=2),
                     account=dict(account_id=2), month=dict(month="2029-02"), hidden=dict(visibility="excluded"), edited=dict(forecast_edited=1),
                     memo=dict(memo="別"), loose=dict(schedule_id=None, occurrence_key=None, origin="manual"), gone=None)
        for case in (dict(today=date(2029, 1, 11)), dict(today=TODAY, end="items"), dict(today=TODAY, end="accounts"), dict(today=TODAY, edited=1)):
            for name, values in wrong.items():
                for which in ("残り", "手", "決まり"):
                    with self.subTest(case=case, name=name, which=which):
                        self.setUp()
                        args = dict(case)
                        today = args.pop("today")
                        id_ = self.leave(hand=True, **args)
                        if which != "残り":
                            id_ = self.sql("SELECT id FROM flows WHERE " + ("schedule_id IS NULL" if which == "手" else "occurrence_key='2028-12'"))[0][0]
                        before, version = self.dump(), self.row(id_)[0][8]
                        if (name, which) == ("loose", "手") or name == "edited" and case.get("edited") and which == "残り":
                            continue  # It is so already.

                        def tampered(*a):
                            changes, told = growth(*a)
                            return [c for c in changes if c.row_id != id_] + [Change("flows", values, id_, version)], told
                        with patch.object(horizon, "growth", tampered), self.assertRaises((StoreError, DatabaseError, ValueError)):
                            self.grow(today)
                        self.assertEqual(self.dump(), before)

    def test_a_change_that_goes_too_far_or_is_left_out_is_not_written(self):
        """直せる行：日付と金額のほかも変える、直さずに残す、のどちらも、何も書かない。"""
        growth = horizon.growth
        for name, extra in dict(memo=dict(memo="別"), edited=dict(forecast_edited=1), origin=dict(origin="manual"), left_out=None).items():
            with self.subTest(name):
                self.setUp()
                id_ = self.leave()
                before = self.dump()

                def tampered(*a):
                    changes, told = growth(*a)
                    return [replace(c, values=c.values | extra) if c.row_id == id_ and extra else c
                            for c in changes if c.row_id != id_ or extra], told
                with patch.object(horizon, "growth", tampered), self.assertRaises((StoreError, DatabaseError)):
                    self.grow()
                self.assertEqual(self.dump(), before)


class Random(Horizon):
    """決まりと直し方を乱数で作り、日を1日ずつ見るだけの別の計算と突き合わせる。"""

    @staticmethod
    def days(rule, first, last, over=False):
        """Every day of the rule, without planner.recurrences: (key, day of payment). With over, by the day of the
        rule instead of the payment: January that is paid in December comes with its own year."""
        start, end, cadence, anchor, day_rule, weekend = rule
        day = first - timedelta(days=10)
        while day <= last + timedelta(days=10):
            tomorrow = day + timedelta(days=1)
            fits = tomorrow.day == 1 if day_rule == "month_end" else (
                day.day == anchor.day or tomorrow.day == 1 and day.day < anchor.day)
            if fits and start <= day <= (end or day) and (cadence == "monthly" or day.month == anchor.month):
                paid = day
                while weekend != "none" and shut(paid):
                    paid += timedelta(days=1 if weekend == "next" else -1)
                if first <= paid and (day if over else paid) <= last:
                    yield str(day)[:4 if cadence == "yearly" else 7], paid
            day = tomorrow

    def plan(self, luck):
        """Fill the plan until December 2028 and return what has to be paid after it, by item."""
        rules, bounds, amounts = {}, {}, {}
        with open_database(self.db, today=TODAY) as db, db:
            for item in range(1, 13):
                until = luck.choice([None] * 5 + [date(2028, 12, 31), date(2029, 5, 9), date(2030, 1, 1)])
                db.execute("INSERT INTO items(id,code,name,kind,active_from,active_to) VALUES (?,?,?,?,'2026-01-01',?)",
                           (item, f"i{item}", f"架空項目{item}", luck.choice(["expense", "income"]), until and str(until)))
                kind, = db.execute("SELECT kind FROM items WHERE id = ?", (item,)).fetchone()
                start = date(2027, 1, 1) + timedelta(days=luck.choice([0, 0, 40, 364, 500, 720]))
                end = luck.choice([None] * 4 + [date(2028, 12, 31), date(2028, 12, 30), date(2029, 1, 1), date(2028, 6, 30),
                                                date(2029, 6, 30), date(2029, 12, 31), date(2030, 12, 31)])
                end = end if end is None or end >= start else None
                anchor = start + timedelta(days=luck.randrange(360))
                if luck.random() < .4:
                    anchor = date(anchor.year, 12 if anchor.month < 12 else 1, luck.choice([1, 30, 31]))
                    anchor = anchor if anchor >= start else anchor.replace(year=anchor.year + 1)
                rule = (start, end, luck.choice(["monthly", "monthly", "yearly"]), anchor,
                        luck.choice(["anchor", "anchor", "month_end"]), luck.choice(["none", "previous", "next"]))
                amount = luck.randrange(1, 90000)
                db.execute("""INSERT INTO recurrences(id,item_id,account_id,start_on,end_on,cadence,anchor_on,day_rule,weekend,amount_yen,payday)
                              VALUES (?,?,1,?,?,?,?,?,?,?,0)""",
                           (item, item, str(start), end and str(end), rule[2], str(anchor), *rule[4:], amount))
                for key, on in self.days(rule, date(2027, 1, 1), min(date(2028, 12, 31), until or date.max)):
                    stopped, edited = luck.random() < .1, luck.random() < .1
                    db.execute("""INSERT INTO flows(kind,item_id,account_id,forecast_on,forecast_yen,origin,schedule_id,
                                                    occurrence_key,visibility,forecast_edited)
                                  VALUES (?,?,1,?,?,'recurring',?,?,?,?)""",
                               (kind, item, str(on), 7 if edited else amount, item, key,
                                "excluded" if stopped else "visible", int(edited)))
                    set_months(db)
                rules[item], bounds[item], amounts[item] = rule, until, amount
            moves = []
            for _ in range(luck.randrange(60)):
                on, yen = date(2027, 1, 1) + timedelta(days=luck.randrange(731)), luck.randrange(1, 9000)
                of, deleted = luck.choice([1, 2]), luck.random() < .2
                db.execute("""INSERT INTO flows(kind,account_id,to_account_id,forecast_on,forecast_yen,origin,visibility)
                              VALUES ('transfer',?,?,?,?,'manual',?)""", (of, 3 - of, str(on), yen, "excluded" if deleted else "visible"))
                if on.year == 2028 and not deleted:
                    moves.append((on.month, 28 if (on.month, on.day) == (2, 29) else on.day, of, yen))
        self.wanted_moves = sorted((str(date(year, month, day)), of, 3 - of, yen)
                                   for year in (2029, 2030, 2031) for month, day, of, yen in moves)
        return lambda last: {item: [(str(on), amounts[item]) for _, on in self.days(
            rules[item], date(2029, 1, 1), last, True) if on <= (bounds[item] or on)] for item in rules}

    def test_against_a_plain_count_of_the_days(self):
        for seed in range(40):
            with self.subTest(seed=seed):
                case = type(self)("setUp")
                case.setUp()
                try:
                    wanted, before = case.plan(luck := random.Random(seed)), case.dump()
                    steps = [TODAY, date(2027, 7, 1), date(2028, 7, 1)]
                    for day in steps[luck.randrange(3):]:  # One year after the other, or several at once.
                        case.grow(day)
                    after = case.dump()
                    self.assertEqual(after["flows"][:len(before["flows"])], before["flows"])
                    self.assertEqual(after["recurrences"], before["recurrences"])
                    data = load_planner_data(case.db)
                    self.assertEqual(data.plan_end, date(2031, 12, 31))
                    paid = {item: [] for item in range(1, 13)}
                    for row in sorted(data.flows, key=lambda row: row.forecast_on):
                        if row.kind != "transfer" and row.forecast_on.year > 2028 and row.visibility == "visible":
                            paid[data.flow_item_ids[row.id]].append((str(row.forecast_on), row.forecast_yen))
                    self.assertEqual(paid, wanted(data.plan_end))
                    self.assertEqual(sorted((str(row.forecast_on), row.account_id, row.to_account_id, row.forecast_yen)
                                            for row in data.flows if row.kind == "transfer" and row.forecast_on.year > 2028),
                                     case.wanted_moves)
                finally:
                    case.doCleanups()


class Safe(Horizon):
    def test_a_break_leaves_nothing_behind(self):
        self.rule("家賃")
        before = self.dump()
        with patch("planner.store._record_rows", side_effect=OSError("架空")), self.assertRaises(Exception):
            self.grow()
        self.assertEqual(self.dump(), before)
        self.assertIsNotNone(horizon.missing(self.db, TODAY))
        self.grow()
        self.assertEqual(len(self.paid("家賃", 2029)), 12)

    def test_a_backup_is_made_first(self):
        self.rule("家賃")
        self.grow()
        file, = self.root.rglob("*growth*")
        with closing(sqlite3.connect(file)) as copy:
            self.assertEqual(copy.execute("SELECT plan_end_month FROM settings").fetchone(), ("2028-12",))

    def edit(self, *changes, operation="recurrence-revise"):
        return save_operation(operation, changes, path=self.db, today=TODAY)

    def undo(self, day=TODAY):
        undo_operation(path=self.db, request_key="k", expected_day=day, today=day,
                       expected_revision=load_planner_data(self.db).revision)

    def test_what_was_edited_before_can_no_longer_be_undone(self):
        """足した年の元になった操作だけを戻すと、年と食い違う。取消を禁止し、DBの版番号は9のままにする。"""
        id_ = self.rule("家賃")
        self.edit(Change("recurrences", {"amount_yen": 9000}, id_, 1))
        self.grow()
        with self.assertRaises(NoUndo):
            latest_undo(self.db, expected_revision=load_planner_data(self.db).revision)
        before = self.dump()
        with self.assertRaises(NoUndo):
            self.undo()
        self.assertEqual(self.dump(), before)
        self.assertEqual(self.sql("PRAGMA user_version"), [(9,)])

    def test_what_does_not_add_up_is_not_written(self):
        """数・日・額・前からある行のどれが違っても、何も書かない。"""
        self.rule("家賃")
        self.rows("やめた", self.year(2028), visibility="excluded", yen=0)
        self.rows("旅行", ["2028-05"])
        Added.move(self, "2028-05-20", 100), Added.move(self, "2028-06-20", 200)
        before, growth, transfers = self.dump(), horizon.growth, horizon.transfers
        first = self.sql("SELECT id, version FROM flows ORDER BY id LIMIT 1")[0]
        payment = lambda change: change.values.get("schedule_id")

        def one(changes, wanted, **values):
            at = next(i for i, change in enumerate(changes) if bool(payment(change)) is wanted)
            return changes[:at] + [replace(changes[at], values=changes[at].values | values)] + changes[at + 1:]
        for name, broken in dict(
            missing=lambda c: c[1:], none=lambda c: [x for x in c if not payment(x)],
            amount=lambda c: one(c, True, forecast_yen=1), day=lambda c: one(c, True, forecast_on=date(2029, 1, 24)),
            hidden=lambda c: one(c, True, visibility="excluded"),
            shown=lambda c: one(c, False, visibility="visible"),
            old=lambda c: [*c, Change("flows", {"forecast_yen": 1}, *first)],
            renamed=lambda c: [*c, Change("items", {"name": "別"}, 1, 1)],
        ).items():
            def wrong(*args):
                changes, told = growth(*args)
                return broken(changes), told
            with self.subTest(name), patch.object(horizon, "growth", wrong):
                with self.assertRaisesRegex(StoreError, "照合"):
                    self.grow()
                self.assertEqual(self.dump(), before)
                self.assertEqual(horizon.missing(self.db, TODAY)[0], "2029-12")
        for name, broken in dict(
            missing=lambda c: c[1:], twice=lambda c: [*c, c[0]], amount=lambda c: one(c, False, forecast_yen=101),
            day=lambda c: one(c, False, forecast_on=date(2029, 5, 21)),
            turned=lambda c: one(c, False, account_id=2, to_account_id=1),
        ).items():
            with self.subTest("transfer " + name), patch.object(
                    horizon, "transfers", lambda *args: (broken(transfers(*args)[0]), 0)):
                with self.assertRaisesRegex(StoreError, "資金移動"):
                    self.grow()
                self.assertEqual(self.dump(), before)
        self.grow()
        self.assertEqual(len(self.paid("家賃", 2029)), 12)
        self.assertEqual(self.sql("SELECT sum(forecast_yen) FROM flows WHERE kind='transfer' AND forecast_on > '2028'"), [(600,)])

    def test_an_edit_after_the_addition_is_undone_as_usual(self):
        self.rule("家賃")
        self.grow()
        id_, version = self.sql("SELECT id, version FROM flows WHERE occurrence_key = '2029-03'")[0]
        self.edit(Change("flows", {"forecast_yen": 1}, id_, version), operation="row-plan")
        self.undo()
        self.assertEqual(len(self.paid("家賃", 2029)), 12)
        self.assertEqual(load_planner_data(self.db).plan_end, date(2029, 12, 31))

    def test_it_is_told_once_with_every_item(self):
        self.rule("家賃")
        self.rows("電気", self.year(2028))
        self.rows("旅行", ["2028-05"])
        self.rows("やめた", self.year(2028), visibility="excluded", yen=0)
        self.grow()
        note, = horizon.news(self.db)
        self.assertEqual((note["first"], note["last"]), ("2029-01", "2029-12"))
        self.assertEqual([note[kind] for kind in ("on", "new", "open", "off")],
                         [["家賃（架空1）"], ["電気（架空1）"], ["旅行（架空1）"], ["やめた（架空1）"]])
        years.write(self.db, seen=note["key"])
        self.assertEqual(horizon.news(self.db), [])
        # The clock goes back, and another year is added: it is told all the same.
        with patch("planner.store.datetime") as clock:
            clock.now.return_value = datetime(2020, 1, 1, tzinfo=TOKYO)
            self.grow(date(2027, 7, 1))
        self.assertEqual([note["last"] for note in horizon.news(self.db)], ["2030-12"])


class Pages(Horizon, unittest.IsolatedAsyncioTestCase):
    HOST = "http://127.0.0.1:8896"

    def serve(self, day=TODAY):
        self.app = create_app(self.db, today=day)
        return self.app.router.lifespan_context(self.app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url=self.HOST, headers={"Origin": self.HOST})

    async def test_the_first_page_adds_the_year_and_tells_until_confirmed(self):
        self.rule("家賃")
        self.rows("旅行", ["2028-05"])
        life, client = self.serve()
        async with life, client:
            first = await client.get("/table")
            self.assertIn("2029年の分を追加しました", first.text)
            self.assertIn("家賃（架空1）", first.text)
            self.assertIn('last&#34;: &#34;2029-12-31', first.text)
            for tab in ("/items", "/", "/settings"):
                self.assertIn("分を追加しました", (await client.get(tab)).text, tab)
            note = {key: value for key, value in horizon.news(self.db)[0].items() if key not in ("moves", "left")}
            seen = re.search('name="seen" value="([^"]+)"', first.text)[1]
            answer = await client.post("/edit/years", data={"seen": seen}, headers={"Referer": self.HOST + "/items"})
            self.assertEqual((answer.status_code, answer.headers["location"]), (303, "/items"))
            self.assertNotIn("分を追加しました", (await client.get("/table")).text)
            history = await client.get("/history")
            self.assertIn("年の追加", history.text)
            self.assertIn("「未定」にした項目", history.text)
            self.assertIn("追加した資金移動", history.text)
            # A note without transfer counts.
            history_context("2026-12-28T00:00:00+09:00", "horizon-grow", {"note": note})
            with patch("planner.horizon.news", return_value=[note]):
                page = (await client.get("/table")).text
            self.assertIn("分を追加しました", page)
            self.assertNotIn("資金移動 件", page)
            self.assertNotIn("1件ずつ追加しました", page)

    async def test_the_history_opens_with_what_an_earlier_version_wrote(self):
        """知らせの一部の項目がない記録でも履歴を開ける。"""
        self.rule("家賃")
        self.grow()
        payload, = self.sql("SELECT payload FROM edit_history WHERE operation='horizon-grow'")[0]
        for missing in (["hand"], ["hand", "off"], ["on", "new", "open", "off", "hand", "moves", "left"]):
            with self.subTest(missing=missing):
                record = json.loads(payload)
                for key in missing:
                    record["note"].pop(key, None)
                self.sql("INSERT INTO edit_history(saved_at, operation, business_day, revision, payload) "
                         "VALUES ('2026-12-01T00:00:00+09:00', 'horizon-grow', '2026-12-01', 1, ?)",
                         json.dumps(record))
                life, client = self.serve()
                async with life, client:
                    for page in ("/history", "/table", "/items", "/settings"):
                        answer = await client.get(page)
                        self.assertEqual(answer.status_code, 200, page)
                        if page == "/history":
                            self.assertIn("年の追加", answer.text)

    async def test_years_are_chosen_on_the_settings_page(self):
        self.rule("家賃")
        life, client = self.serve()
        async with life, client:
            await client.get("/table")
            rows = self.dump()
            self.assertEqual((await client.post("/edit/years", data={"years": "1"})).status_code, 303)
            page = await client.get("/table")
            self.assertIn('last&#34;: &#34;2027-12-31', page.text)
            self.assertEqual(self.dump(), rows)
            for bad in ({"years": "0"}, {"years": "11"}, {"years": "x"}, {}, {"years": "3", "seen": "x"}):
                self.assertEqual((await client.post("/edit/years", data=bad)).status_code, 422, bad)
            self.assertEqual((await client.post("/edit/years", data={"years": "5"}, headers={"Origin": "http://x"})).status_code, 403)
            await client.post("/edit/years", data={"years": "5"})
            self.assertIn('value="5" selected', (await client.get("/settings")).text)
            self.assertEqual(load_planner_data(self.db).plan_end, date(2031, 12, 31))

    async def test_a_revision_also_changes_the_years_not_shown(self):
        id_ = self.rule("家賃")
        life, client = self.serve()
        async with life, client:
            await client.get("/table")
            await client.post("/edit/years", data={"years": "1"})
            path = f"/edit/recurrences/{id_}"
            await client.post("/edit/years", data={"seen": horizon.news(self.db)[0]["key"]})
            form = hidden_fields(await client.get(path)) | dict(
                account_id="1", item_id="1", start_on="2027-01-01", end_on="", cadence="monthly", anchor_on="2027-01-25",
                day_rule="anchor", weekend="none", amount_yen="8100", payday="0")
            shown = await client.post(path, data=form)
            self.assertEqual(shown.status_code, 200, re.findall("role=.alert.>([^<]*)", shown.text))
            self.assertEqual((await client.post(path, data=hidden_fields(shown) | {"step": "save"})).status_code, 303)
        self.assertEqual({yen for n in (2027, 2028, 2029) for _, yen in self.paid("家賃", n)}, {8100})

    async def test_the_day_changes_while_the_app_is_open(self):
        self.rule("家賃")
        with patch("planner.web.datetime") as clock, patch("planner.store.business_day") as store_day:
            clock.now.return_value.date.return_value = store_day.return_value = TODAY
            life, client = self.serve(None)
            async with life, client:
                for day, end in ((date(2027, 6, 30), 2029), (date(2027, 7, 1), 2030)):
                    clock.now.return_value.date.return_value = store_day.return_value = day
                    self.assertEqual((await client.get("/table")).status_code, 200)
                    self.assertEqual(load_planner_data(self.db).plan_end, date(end, 12, 31))

    async def test_a_failure_is_told_and_not_tried_on_every_page(self):
        self.rule("家賃")
        life, client = self.serve()
        async with life, client:
            with patch("planner.horizon.growth", side_effect=KeyError("架空")) as tried:
                for _ in range(3):
                    page = await client.get("/table")
                    self.assertEqual(page.status_code, 200)
                    self.assertIn("2029年分を追加できませんでした", page.text)
            self.assertEqual(tried.call_count, 1)
            self.assertIn('last&#34;: &#34;2028-12-31', page.text)

    async def test_what_the_user_stops_on_the_page_stays_stopped(self):
        """画面で止めた項目・1か月だけ使わない項目・決まりを毎月変えた項目が、足した年でどうなるか。"""
        self.rows("止める", self.year(2028))
        self.rows("12月だけなし", self.year(2028))
        id_ = self.rule("決まりを止める")
        life, client = self.serve(date(2028, 5, 1))
        years.write(self.db, years=1)

        async def act(url, **fields):
            snapshot = f"2028-05-01:{load_planner_data(self.db).revision}"
            answer = await client.post(url, json=dict(fields, snapshot=snapshot, key=uuid4().hex))
            self.assertEqual(answer.status_code, 200, answer.text[:300])
        async with life, client:
            await act("/edit/items", action="stop", item=str(self.items["止める"]), account="1", id="", since="2028-08")
            await act("/edit/items", action="stop", item=str(self.items["決まりを止める"]), account="1", id=str(id_), since="2028-08")
            december = self.sql("SELECT id FROM flows WHERE item_id = ? AND forecast_on = '2028-12-10'", self.items["12月だけなし"])[0][0]
            await act("/edit/table", action="exclude", id=str(december))
            years.write(self.db, years=2)
            self.assertEqual((await client.get("/items")).status_code, 200)
        for name, wanted in (("止める", "－"), ("決まりを止める", "－"), ("12月だけなし", "未定")):
            self.assertEqual(self.shown(name, 2029, date(2028, 5, 1)), [wanted] * 12, name)

    async def test_the_undo_menu_is_not_empty_beside_an_editor(self):
        id_ = self.rule("家賃")
        self.grow()
        save_operation("recurrence-revise", [Change("recurrences", {"amount_yen": 9000}, id_, 1)], path=self.db, today=TODAY)
        life, client = self.serve()
        async with life, client:
            page = await client.get(f"/edit/recurrences/{id_}?view=items")
            menu = re.search('<div id="undo-menu".*?</div>', page.text, re.S)[0]
            self.assertIn("元に戻す", menu)


if __name__ == "__main__":
    unittest.main()
