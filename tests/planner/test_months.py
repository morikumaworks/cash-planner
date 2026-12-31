"""For which month a payment is, on the pages: what is told, how it is changed, and what may be wrong."""

import unittest
from datetime import date

from planner import calculate, years
from planner.db import open_database
from planner.loading import load_planner_data
from tests.planner.test_web_items import CARD, RENT, SALARY, TODAY, Items as Base


class Months(Base):
    def balances(self):
        data = load_planner_data(self.db, today=TODAY)
        plan = calculate(data.accounts, data.flows, data.adjustments, today=TODAY, display_start=TODAY, plan_end=data.plan_end)
        return {day: {id_: cell.balance for id_, cell in cells.items()} for day, cells in plan.cells.items()}

    def month_ends(self, item, yen=700):
        """The last day of each month moved to the next business day, as a sheet has it. The amounts keep it from a rule."""
        from planner.loading import Recurrence
        from planner.recurrences import occurrence
        rule = Recurrence(item, 1, date(2020, 1, 1), None, "monthly", date(2000, 1, 31), "month_end", "next", 1, 0)
        days = {f"{y}-{m:02}": str(occurrence(rule, y, m)[1]) for y in (2027, 2028) for m in range(1, 13)}
        self.add(*((item, day, yen + n) for n, day in enumerate(days.values()) if day <= "2028-12-31"))
        return days

    async def test_one_payment_changes_its_month_and_nothing_else(self):
        self.add((RENT, "2027-01-04", 500))
        await self.page()
        row = self.column(RENT)["months"]["2027-01"][0]
        self.assertTrue(row["free"])
        before = self.balances()
        told = await self.send("check", then="months", moves=f"{row['id']}:2026-12")
        self.assertIn("2027年1月の分 → 2026年12月の分", told["lines"][0])
        await self.send("months", moves=f"{row['id']}:2026-12")
        self.assertEqual(self.cells(RENT), {"2026-12": [("2027-01-04", 500)]})
        self.assertEqual(self.balances(), before)
        await self.send("undo")
        self.assertEqual(self.cells(RENT), {"2027-01": [("2027-01-04", 500)]})

    async def test_what_cannot_be_changed(self):
        self.add((RENT, "2027-01-04", 500))
        await self.page()
        await self.rule(CARD, 10, 100, since="2027-01")
        ruled, id_ = self.column(CARD)["months"]["2027-03"][0], self.column(RENT)["months"]["2027-01"][0]["id"]
        self.assertFalse(ruled["free"])
        before = self.tables()
        for moves in (f"{ruled['id']}:2027-04", "999:2027-04", f"{id_}:2027-01", f"{id_}:2027-13", f"{id_}:", f"{id_}:2040-01",
                      "", f"{id_}:2026-12,{id_}:2027-02"):
            with self.subTest(moves=moves):
                await self.send("months", 422, moves=moves)
        self.assertEqual(self.tables(), before)

    async def test_the_day_moves_and_the_month_is_told(self):
        self.add((RENT, "2026-12-28", 500))
        await self.page()
        id_ = self.column(RENT)["months"]["2026-12"][0]["id"]
        await self.send("plan", id=id_, day="2027-01-04", yen="500")
        self.assertIn("12月分のままです", self.state["notice"])
        await self.send("plan", id=id_, day="2027-01-05", yen="500")
        self.assertNotIn("月分のまま", self.state["notice"])  # It had left its month before.
        async with self.client() as client:
            self.assertIn("12月分", (await client.get("/daily?month=2027-01")).text)
            self.assertIn("&#34;month&#34;: &#34;2026-12&#34;", (await client.get("/table")).text)

    async def test_payments_that_may_be_in_another_month_are_found_and_changed(self):
        days = self.month_ends(RENT)
        self.months(CARD, 10, 100)
        self.add((SALARY, "2027-03-01", 9), (SALARY, "2027-03-02", 9))  # Two at the beginning of a month are meant so.
        await self.page()
        found = self.state["doubtful"]
        self.assertEqual({r["day"]: r["to"] for r in found}, {on: m for m, on in days.items() if on[:7] != m and on <= "2028-12-31"})
        self.assertTrue(found and all(r["sure"] for r in found))
        before, copies = self.balances(), len(list(self.root.glob("backups/*.sqlite")))
        moves = ",".join(f"{r['id']}:{r['to']}" for r in found)
        told = await self.send("check", then="months", moves=moves)
        self.assertEqual(told["count"], len(found))
        await self.send("months", moves=moves)
        self.assertEqual(self.state["doubtful"], [])
        self.assertEqual({m: [day for day, _ in v] for m, v in self.cells(RENT).items()},
                         {m: [on] for m, on in days.items() if on <= "2028-12-31"})
        self.assertEqual(self.balances(), before)
        self.assertGreater(len(list(self.root.glob("backups/*.sqlite"))), copies)
        await self.send("undo")
        self.assertEqual(len(self.state["doubtful"]), len(found))

    async def test_what_the_user_says_is_right_is_not_asked_again(self):
        self.month_ends(RENT)
        await self.page()
        first, *rest = self.state["doubtful"]
        before = self.tables()
        await self.send("months_seen", ids=first["id"])
        self.assertEqual(self.state["doubtful"], rest)
        self.assertEqual(self.tables(), before)
        years.write(self.db, years=4)  # The other file beside the database is another thing.
        await self.page()
        self.assertEqual(self.state["doubtful"], rest)
        await self.send("plan", id=first["id"], day=first["day"][:8] + "09", yen="5")
        years.write_months_seen(self.db, ())
        years._months_file(self.db).write_text("broken")
        await self.page()

    async def test_paid_in_another_month_than_planned(self):
        self.add((RENT, "2026-10-30", 500), (CARD, "2026-10-30", 500))
        with open_database(self.db, today=TODAY) as db, db:
            db.execute("UPDATE flows SET actual_state='confirmed', actual_on='2026-11-02', actual_yen=500")
            db.execute("UPDATE flows SET month='2026-11' WHERE item_id=?", (RENT,))
        await self.page()
        found, = self.state["doubtful"]
        self.assertEqual((found["month"], found["to"], found["sure"]), ("2026-11", "2026-10", False))


    async def test_a_month_set_by_the_user_is_not_read_again(self):
        self.add(*((RENT, f"{y}-{m:02}-10", 200 if m == 6 else 100) for y in (2027, 2028) for m in range(1, 13)))
        await self.page()
        self.assertTrue(self.column(RENT)["bundle"])
        id_ = self.column(RENT)["months"]["2027-06"][0]["id"]
        await self.send("months", moves=f"{id_}:2027-05")
        self.assertFalse(self.column(RENT)["bundle"])
        self.assertEqual(self.state["doubtful"], [])
        self.assertEqual([r["id"] for r in self.column(RENT)["months"]["2027-05"]][-1], id_)

    async def test_months_that_change_with_the_bundle_are_told(self):
        """月末・後の営業日で、6月だけ加算の並び。まとめ直すと、翌月へ動いた分の月が変わることを確認に出す。"""
        from planner.loading import Recurrence
        from planner.recurrences import occurrence
        rule = Recurrence(RENT, 1, date(2020, 1, 1), None, "monthly", date(2000, 1, 31), "month_end", "next", 1, 0)
        self.add(*((RENT, str(on), 200 if m == 6 else 100) for y in (2027, 2028) for m in range(1, 13)
                   if (on := occurrence(rule, y, m)[1]) <= date(2028, 12, 31)))
        await self.page()
        self.assertTrue(self.column(RENT)["bundle"])
        told = " ".join((await self.send("check", then="bundle", item=str(RENT), account="1"))["lines"])
        self.assertIn("2027年2月1日（月） → 2027年1月の分", told)

    async def test_two_payments_in_one_month_after_the_change_are_told(self):
        self.add((RENT, "2027-05-10", 1), (RENT, "2027-06-10", 2))
        await self.page()
        id_ = self.column(RENT)["months"]["2027-06"][0]["id"]
        told = await self.send("check", then="months", moves=f"{id_}:2027-05")
        self.assertTrue(any("2027年5月" in line and "2件" in line for line in told["lines"]), told)

def load_tests(loader, tests, pattern):
    return loader.loadTestsFromNames([f"{__name__}.Months.{name}" for name in vars(Months) if name.startswith("test_")])


if __name__ == "__main__":
    unittest.main()
