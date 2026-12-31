"""Hand-calculated graph geometry and calendar edges."""

from datetime import date, timedelta
import unittest

from planner import Account, Balance, Cell, Plan
from planner.web_chart import build_chart, chart_end


class ChartTests(unittest.TestCase):
    def chart(self, registered, floor):
        today = date(2026, 11, 30)
        days = [today + timedelta(days=offset) for offset in range(len(registered))]
        account = Account(1, today, floor_yen=floor)

        def balance(value):
            return Balance("unknown" if value is None else "known", value)

        plan = Plan({day: {1: Cell(balance(value))} for day, value in zip(days, registered)},
                    {}, {}, {}, {}, {})
        return build_chart(plan, account, today, days[-1])

    def test_coordinates_steps_gap_and_floor(self):
        chart = self.chart([100, None, -100, 50], 25)
        self.assertEqual(chart["registered"], "M128.0,18.0 H354.0 M580.0,166.0 H806.0 V55.0 H1032.0")
        self.assertEqual(chart["zero"], 92)
        self.assertEqual(chart["floor"], 73.5)
        self.assertEqual(chart["axis"], [(18, 22, "100円"), (55, 59, "50円"), (92, 96, "0円"),
                                         (129, 133, "-50円"), (166, 170, "-100円")])
        self.assertEqual(chart["ticks"], [(128, "今日 11/30"), (354, "12/1")])
        self.assertEqual(chart["shortage_runs"], [(580, 806)])

    def test_single_day_at_signed_64_bit_limits(self):
        chart = self.chart([-(2**63)], 0)
        self.assertEqual(chart["registered"], "M128.0,166.0 H1032.0")
        self.assertEqual(chart["zero"], 18)
        self.assertEqual(chart["shortage_runs"], [(128, 1032)])
        self.assertEqual(chart["axis"][-1][2], "-922.34京円")

    def test_axis_keeps_zero_near_an_extreme_and_round_intermediates(self):
        chart = self.chart([-1, 99_999], 0)
        axis = chart["axis"]
        self.assertEqual([text for _, _, text in axis],
                         ["99,999円", "50,000円", "30,000円", "0円", "-1円"])
        self.assertEqual(axis[-2][0], chart["zero"])
        self.assertTrue(all(second[1] - first[1] >= 14 for first, second in zip(axis, axis[1:])))

    def test_all_unknown_including_zero_floor(self):
        chart = self.chart([None], 0)
        self.assertEqual(chart["registered"], "")
        self.assertEqual(chart["floor"], chart["zero"])
        self.assertEqual(chart["shortage_runs"], [])

    def test_calendar_spans_are_clamped_to_plan_end(self):
        today = date(2023, 11, 30)
        end = date(2024, 7, 31)
        self.assertEqual(chart_end(today, end, "3"), date(2024, 2, 29))
        self.assertEqual(chart_end(today, end, "6"), date(2024, 5, 30))
        for span in ("12", "all"):
            self.assertEqual(chart_end(today, end, span), end)
        self.assertEqual(chart_end(date.max, date.max, "3"), date.max)
