import csv
import unittest
from collections import defaultdict
from dataclasses import replace
from datetime import date
from pathlib import Path

from planner import Account, Balance, BalanceAdjustment, Flow, MonthlyCashFlow, calculate


def day(value):
    return date.fromisoformat(value)


def opening(account_id, on, yen, **kwargs):
    return Account(account_id, on, opening_on=on, opening_yen=yen, **kwargs)


class TrialTest(unittest.TestCase):
    def test_expanded_trial(self):
        trial = Path(__file__).with_name("fixtures")
        ids = {"普通預金": 1, "貯蓄": 2}
        start, end, today = map(day, ("2026-12-01", "2027-11-30", "2026-11-24"))
        accounts = [
            opening(1, today, 300_000, floor_yen=100_000),
            opening(2, today, 500_000, planning=0),
        ]
        flows = []
        transfers = defaultdict(dict)
        with (trial / "events.csv").open(encoding="utf-8", newline="") as stream:
            for event in csv.DictReader(stream):
                if event["口座"] == "カード":
                    continue
                account_id = ids[event["口座"]]
                on, yen = day(event["日付"]), int(event["増減"])
                if event["名称"] == "貯蓄振替":
                    self.assertNotIn(account_id, transfers[on])
                    transfers[on][account_id] = yen
                else:
                    flows.append(Flow(
                        len(flows) + 1, "income" if yen > 0 else "expense",
                        account_id, on, abs(yen), payday=int(event["名称"] == "給与"),
                    ))
        self.assertTrue(transfers)
        for on, legs in transfers.items():
            self.assertEqual(set(legs), {1, 2})
            self.assertLess(legs[1], 0)
            self.assertEqual(legs[1], -legs[2])
            flows.append(Flow(len(flows) + 1, "transfer", 1, on, legs[2], to_account_id=2))

        plan = calculate(accounts, flows, [], today=today, display_start=start, plan_end=end)
        with (trial / "expected_balances.csv").open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), 12)
        for row in rows:
            with self.subTest(month=row["月"]):
                month = day(row["月"] + "-01")
                for name, account_id in ids.items():
                    self.assertEqual(plan.account_months[account_id][month].ending_balance,
                                     Balance("known", int(row[name])))
                self.assertEqual(plan.living_funds_months[month].ending_balance,
                                 Balance("known", int(row["生活資金合計"])))

        notes = (trial / "expected_notes.md").read_text(encoding="utf-8")
        minima = [line.split("|")[1:4] for line in notes.splitlines() if line.startswith("| 20")]
        self.assertEqual(len(minima), 12)
        for month, first, amount in minima:
            summary = plan.account_months[1][day(month.strip() + "-01")]
            self.assertEqual(summary.minimum, Balance("known", int(amount.replace(",", ""))))
            self.assertEqual(summary.minimum_on, day(first.strip()))
        self.assertEqual(plan.below_floor[1], ())


class CalculateTest(unittest.TestCase):
    def test_adoption_at_today_and_across_year(self):
        yesterday, today, tomorrow = map(day, ("2027-12-31", "2028-01-01", "2028-01-02"))
        accounts = [opening(1, yesterday, 100)]
        flows = [
            Flow(1, "expense", 1, yesterday, 10),
            Flow(2, "income", 1, today, 20, payday=1, origin="recurring"),
            Flow(3, "expense", 1, tomorrow, 15),
            Flow(4, "income", 1, tomorrow, 88,
                 actual_state="confirmed", actual_on=yesterday, actual_yen=5),
            Flow(5, "expense", 1, yesterday, 77,
                 actual_state="confirmed", actual_on=today, actual_yen=2),
            Flow(6, "expense", 1, tomorrow, 66,
                 actual_state="none", actual_on=today, actual_yen=0),
            Flow(7, "expense", 1, today, 100, visibility="excluded"),
            Flow(8, "expense", 1, tomorrow, 100, visibility="retired", origin="recurring"),
            Flow(9, "expense", 1, day("2028-01-03"), 100),
        ]
        plan = calculate(accounts, reversed(flows), [], today=today,
                         display_start=yesterday, plan_end=tomorrow)
        expected = {
            yesterday: (95, [(1, -10, "provisional"), (4, 5, "actual")]),
            today: (113, [(2, 20, "provisional"), (5, -2, "actual"), (6, 0, "none")]),
            tomorrow: (98, [(3, -15, "forecast")]),
        }
        for on, (yen, legs) in expected.items():
            with self.subTest(on=on):
                cell = plan.cells[on][1]
                self.assertEqual(cell.balance, Balance("known", yen))
                self.assertEqual([(leg.flow_id, leg.yen, leg.category) for leg in cell.legs], legs)
        salary = plan.cells[today][1].legs[0]
        self.assertEqual((salary.payday, salary.origin), (1, "recurring"))
        self.assertEqual(plan.monthly_cash_flow[day("2027-12-01")], MonthlyCashFlow(5, 10, -5))
        self.assertEqual(plan.monthly_cash_flow[today], MonthlyCashFlow(20, 17, 3))
        self.assertEqual(plan, calculate(accounts, flows, [], today=today,
                                        display_start=yesterday, plan_end=tomorrow))

    def test_active_period_opening_and_unknown_on_leap_day(self):
        start, active, leap, end, after, last = map(day, (
            "2028-02-27", "2028-02-28", "2028-02-29", "2028-03-01", "2028-03-02", "2028-03-03",
        ))
        accounts = [
            Account(1, active, end, floor_yen=100, opening_on=leap, opening_yen=100),
            opening(2, leap, 2_000, planning=0),
            Account(3, after, after),
        ]
        flows = [Flow(1, "expense", 1, active, 10), Flow(2, "expense", 1, leap, 5)]
        adjustments = [BalanceAdjustment(1, active, 999, 7)]
        plan = calculate(accounts, flows, adjustments, today=end, display_start=start, plan_end=last)
        self.assertEqual([plan.cells[d][1].balance for d in plan.cells], [
            Balance("outside"), Balance("unknown"), Balance("known", 95),
            Balance("known", 95), Balance("outside"), Balance("outside"),
        ])
        preopening = plan.cells[active][1]
        self.assertEqual(preopening.legs[0].yen, -10)
        self.assertEqual(preopening.adjustment, adjustments[0])
        self.assertIsNone(preopening.observation_difference_yen)
        self.assertEqual(list(plan.living_funds.values()), [
            Balance("no_targets"), Balance("unknown"), Balance("known", 95),
            Balance("known", 95), Balance("unknown"), Balance("no_targets"),
        ])
        feb = plan.account_months[1][day("2028-02-01")]
        self.assertEqual((feb.first_on, feb.last_on), (active, leap))
        self.assertEqual(feb.ending_balance, Balance("known", 95))
        self.assertEqual(feb.minimum, Balance("unknown"))
        self.assertIsNone(feb.minimum_on)
        march = plan.account_months[1][end]
        self.assertEqual((march.last_on, march.minimum_on), (end, end))
        self.assertEqual(plan.living_funds_months[end].last_on, after)
        self.assertEqual(plan.living_funds_months[end].ending_balance, Balance("unknown"))
        self.assertEqual(plan.below_floor[1], (leap, end))

        mixed = calculate([*accounts, opening(4, active, 70)], flows, adjustments,
                          today=end, display_start=start, plan_end=last)
        self.assertEqual(mixed.living_funds[active], Balance("unknown"))
        self.assertEqual(mixed.living_funds[leap], Balance("known", 165))
        self.assertEqual(mixed.living_funds[after], Balance("unknown"))

    def test_transfer_totals_and_fixed_adjustment(self):
        first, second, third = map(day, ("2028-04-01", "2028-04-02", "2028-04-03"))
        accounts = [opening(1, first, 20, floor_yen=20), opening(2, first, 80)]
        flows = [
            Flow(1, "transfer", 2, second, 50, to_account_id=1, origin="proposal"),
            Flow(2, "expense", 2, second, 22),
        ]
        adjustments = [BalanceAdjustment(2, second, 9, 2)]
        plan = calculate(accounts, flows, adjustments, today=second,
                         display_start=first, plan_end=third)
        source, target = plan.cells[second][2], plan.cells[second][1]
        self.assertEqual((source.legs[0].yen, target.legs[0].yen), (-50, 50))
        self.assertEqual(source.legs[0].flow_id, target.legs[0].flow_id)
        self.assertEqual(target.legs[0].origin, "proposal")
        self.assertEqual(source.balance, Balance("known", 10))
        self.assertEqual(source.observation_difference_yen, 1)
        self.assertEqual(list(plan.living_funds.values()), [
            Balance("known", 100), Balance("known", 80), Balance("known", 80),
        ])
        self.assertEqual(plan.living_funds_months[first].minimum_on, second)
        self.assertEqual(plan.living_funds_months[first].minimum, Balance("known", 80))
        self.assertEqual(plan.monthly_cash_flow[first], MonthlyCashFlow(0, 22, -22))
        self.assertEqual(plan.below_floor[1], ())

        edited_flows = [flows[0], replace(flows[1], forecast_yen=23)]
        edited = calculate(accounts, edited_flows, adjustments, today=second,
                           display_start=second, plan_end=third)
        self.assertEqual(edited.cells[second][2].adjustment.delta_yen, 2)
        self.assertEqual(edited.cells[second][2].observation_difference_yen, 0)
        carried = calculate(accounts, edited_flows, adjustments, today=second,
                            display_start=third, plan_end=third)
        self.assertEqual(carried.cells[third][2].balance, Balance("known", 9))
        self.assertEqual(carried.account_months[2][first].first_on, third)

    def test_invalid_input(self):
        first, today, tomorrow = map(day, ("2028-01-01", "2028-01-02", "2028-01-03"))
        accounts = [opening(1, first, 0), Account(2, today)]
        flow = Flow(1, "income", 1, today, 1)
        confirmed = replace(flow, actual_state="confirmed", actual_on=today, actual_yen=1)
        invalid = [
            (replace(flow, actual_on=today), "pending"),
            (replace(confirmed, actual_on=tomorrow), "after today"),
            (replace(confirmed, actual_yen=0), "positive"),
            (replace(confirmed, actual_state="none"), "zero"),
            (replace(confirmed, visibility="excluded"), "hidden"),
            (replace(flow, visibility="retired", origin="recurring", forecast_edited=1), "retired"),
            (replace(flow, origin="proposal"), "proposal"),
            (replace(flow, kind="expense", payday=1), "payday"),
            (replace(flow, kind="transfer", to_account_id=1), "different destination"),
            (replace(flow, kind="transfer", to_account_id=2, forecast_yen=0), "positive"),
            (replace(flow, kind="transfer", to_account_id=2, forecast_on=first), "forecast_on"),
            (replace(confirmed, kind="transfer", to_account_id=2, actual_on=first), "actual_on"),
            (replace(flow, forecast_yen=1.5), "integer yen"),
            (replace(flow, forecast_on="2028-01-01"), "must be a date"),
        ]
        options = dict(today=today, display_start=first, plan_end=tomorrow)
        for invalid_flow, message in invalid:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                calculate(accounts, [invalid_flow], [], **options)
        with self.assertRaisesRegex(ValueError, "unique integer"):
            calculate(accounts, [flow, flow], [], **options)
        with self.assertRaisesRegex(ValueError, "set together"):
            calculate([replace(accounts[0], opening_yen=None)], [], [], **options)
        adjustment = BalanceAdjustment(1, today, 0, 0)
        with self.assertRaisesRegex(ValueError, "one adjustment"):
            calculate(accounts, [], [adjustment, adjustment], **options)
        with self.assertRaisesRegex(ValueError, "after today"):
            calculate(accounts, [], [replace(adjustment, on_date=tomorrow)], **options)
        with self.assertRaisesRegex(OverflowError, "closing balance"):
            calculate([replace(accounts[0], opening_yen=2**63 - 1)], [flow], [], **options)
