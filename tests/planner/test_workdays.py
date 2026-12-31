import unittest
from collections import Counter
from dataclasses import replace
from datetime import date, timedelta

from planner import Flow, horizon
from planner.loading import Recurrence
from planner.recurrences import occurrence
from planner.workdays import SPAN, closed, holidays, moved
from tests.planner import test_new_year
from tests.planner.test_new_year import payment, shut

# 内閣府「国民の祝日について」の一覧（2026-12-29 に確認）。計算を写さず、公表された日付を書く。
PUBLISHED = {
    2022: "1/1 1/10 2/11 2/23 3/21 4/29 5/3 5/4 5/5 7/18 8/11 9/19 9/23 10/10 11/3 11/23",
    2023: "1/1 1/2 1/9 2/11 2/23 3/21 4/29 5/3 5/4 5/5 7/17 8/11 9/18 9/23 10/9 11/3 11/23",
    2024: "1/1 1/8 2/11 2/12 2/23 3/20 4/29 5/3 5/4 5/5 5/6 7/15 8/11 8/12 9/16 9/22 9/23 10/14 11/3 11/4 11/23",
    2025: "1/1 1/13 2/11 2/23 2/24 3/20 4/29 5/3 5/4 5/5 5/6 7/21 8/11 9/15 9/23 10/13 11/3 11/23 11/24",
    2026: "1/1 1/12 2/11 2/23 3/20 4/29 5/3 5/4 5/5 5/6 7/20 8/11 9/21 9/22 9/23 10/12 11/3 11/23",
    2027: "1/1 1/11 2/11 2/23 3/21 3/22 4/29 5/3 5/4 5/5 7/19 8/11 9/20 9/23 10/11 11/3 11/23",
}


class Workdays(unittest.TestCase):
    def test_published(self):
        for year, days in PUBLISHED.items():
            self.assertEqual({f"{d.month}/{d.day}" for d in holidays(year)}, set(days.split()), year)

    def test_examples(self):
        for day, way, wanted in [
                ("2026-04-25", "previous", "2026-04-24"), ("2025-04-27", "next", "2025-04-28"),
                ("2025-01-01", "next", "2025-01-06"), ("2026-01-01", "next", "2026-01-05"),
                ("2025-05-31", "next", "2025-06-02"), ("2025-02-23", "previous", "2025-02-21"),
                ("2025-02-23", "next", "2025-02-25"), ("2026-09-20", "next", "2026-09-24"),
                ("2025-12-31", "previous", "2025-12-30"), ("2028-02-28", "next", "2028-02-28"),
                ("2026-05-03", "none", "2026-05-03")]:
            self.assertEqual(moved(date.fromisoformat(day), way), date.fromisoformat(wanted))

    def test_never_far_and_never_two_months_on_one_day(self):
        for way in ("previous", "next"):
            for number in range(1, 32):
                rule = Recurrence(1, 1, date(2020, 1, 1), None, "monthly", date(2000, 1, number), "anchor", way, 1, 0)
                days = [occurrence(rule, year, month) for year in range(2026, 2100) for month in range(1, 13)]
                self.assertLess(max(abs((a - b).days) for a, b in days), SPAN)
                self.assertEqual(sorted({b for _, b in days}), [b for _, b in days])

    def test_against_another_way_to_count(self):
        day = date(2026, 1, 1)
        while day.year <= 2040:
            self.assertEqual(closed(day), shut(day), day)
            day += timedelta(days=1)

    def test_ends_of_the_calendar(self):
        self.assertEqual(moved(date(1, 1, 1), "none"), date(1, 1, 1))
        self.assertIsNone(moved(date(1, 1, 1), "previous"))
        self.assertIsNone(moved(date(9999, 12, 31), "next"))


class LooseYears(unittest.TestCase):
    """An item without a rule, on the same day every month, goes on with neither a payment twice nor one missing."""
    setUp = test_new_year.NewYear.setUp

    def test_goes_on(self):
        for end in range(2028, 2036):
            for number in (1, 2, 3, 4, 10, 25, 29, 30, 31):
                for way in ("previous", "next"):
                    days = [payment(y, m, number, way) for y in range(end - 2, end + 3) for m in range(1, 13)]
                    have = [day for day in days if end - 1 <= day.year <= end]
                    rows = [Flow(i, "expense", 1, day, 100) for i, day in enumerate(have, 1)]
                    data = replace(self.data, plan_end=date(end, 12, 31), flows=rows, recurrences={},
                                   flow_occurrences={}, flow_metadata={r.id: (1,) for r in rows},
                                   flow_item_ids={r.id: 1 for r in rows})
                    changes, told = horizon.growth(data, date(end + 1, 12, 31), lambda rows: False)
                    if told["open"]:
                        continue  # The last year does not show twelve payments: it waits, and says so.
                    added = [c.values["forecast_on"] for c in changes if c.table == "flows"]
                    with self.subTest(end=end, number=number, way=way):
                        self.assertEqual(max(Counter(have + added).values()), 1)
                        # January that is paid in December comes with its own year.
                        later = payment(end + 2, 1, number, way)
                        wanted = {day for day in days if end - 1 <= day.year <= end + 1 and day != later}
                        self.assertLessEqual(wanted, set(have + added))
