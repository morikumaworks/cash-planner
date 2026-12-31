"""a rule with an amount added in some months, or paid only in some months."""

import re
import unittest
from datetime import date

from planner.db import open_database
from planner.loading import load_planner_data, whole
from planner.recurrences import discrepancies, row_month
from planner.web_items import view
from tests.planner.test_web_items import BONUS, CARD, RENT, SALARY, TODAY, Items


class SomeMonths(Items):
    # Only the helpers are taken over, not the tests.
    def amounts(self, item):
        """What is paid for each month, as saved."""
        data = whole(load_planner_data(self.db, today=TODAY))
        found = {}
        for row in data.flows:
            if row.visibility == "visible" and data.flow_item_ids.get(row.id) == item:
                self.assertNotIn(row_month(data, row), found)
                found[row_month(data, row)] = row.forecast_yen
        self.assertFalse(discrepancies(data, TODAY, {(item, 1)}))
        return found

    def want(self, base, extra, first="2027-01", last="2028-12"):
        return {m: (base or 0) + extra.get(int(m[5:]), 0) for y in (2027, 2028) for n in range(1, 13)
                if first <= (m := f"{y}-{n:02}") <= last and (base or n in extra)}

    async def setting(self, item, base, extra, *, mode=None, day="10", since="2027-01", **more):
        mode = mode if mode is not None else "+" if base else "="
        return dict(item=str(item), account="1", day=day, weekend="none", yen=str(base or ""), mode=mode,
                    **({} if self.column(item)["rule"] else {"since": since}),
                    **{f"m{m}": str(v) for m, v in extra.items()}, **more)

    async def decide(self, *args, **more):
        fields = await self.setting(*args, **more)
        told = await self.send("check", then="rule", **fields)
        await self.send("rule", **fields)
        return told

    async def month(self, item, month, yen):
        row = self.column(item)["months"][month][0]
        await self.send("plan", id=row["id"], day=row["day"], yen=yen)

    async def test_switching(self):
        await self.page()
        await self.decide(RENT, 400, {})
        steps = [(400, {1: 300, 7: 500}), (None, {6: 3000, 12: 3500}), (400, {1: 300}), (400, {1: 200, 12: 1}), (500, {}),
                 (None, {2: 7}), (600, {2: 7})]
        before = self.want(400, {})
        for base, extra in steps:
            await self.decide(RENT, base, extra)
            self.assertEqual(self.amounts(RENT), self.want(base, extra))
            self.assertEqual(self.column(RENT)["unset"], [])
            await self.send("undo")
            self.assertEqual(self.amounts(RENT), before)
            await self.decide(RENT, base, extra)
            before = self.want(base, extra)

    async def test_the_check_names_the_months(self):
        await self.page()
        await self.decide(RENT, 400, {})
        lines = (await self.decide(RENT, 400, {1: 300, 7: 500}))["lines"]
        self.assertIn("1月（2027〜2028年）：400円 → 700円", lines)
        self.assertIn("7月（2027〜2028年）：400円 → 900円", lines)
        self.assertFalse(any("2月" in line for line in lines))
        lines = (await self.decide(RENT, None, {7: 900}))["lines"]
        self.assertIn("2〜6・8〜12月（2027〜2028年）：400円 → －", lines)
        self.assertIn("1月（2027〜2028年）：700円 → －", lines)
        self.assertFalse(any(line.startswith("7月") for line in lines))
        # The usual change of one amount is told as before.
        await self.decide(SALARY, 400, {})
        lines = (await self.decide(SALARY, 500, {}))["lines"]
        self.assertFalse(any("→" in line for line in lines))

    async def test_a_changed_month_under_an_earlier_setting_is_not_paid_twice(self):
        """The later setting does not pay in that month, so the row stayed with the setting before it."""
        await self.page()
        await self.decide(RENT, 300, {})
        await self.month(RENT, "2028-11", "77")
        await self.send("from", item=str(RENT), account="1", month="2028-08", day="10", weekend="none", yen="800")
        await self.send("rule", **await self.setting(RENT, None, {1: 900, 9: 100}), id=self.column(RENT)["sections"][-1]["id"])
        await self.send("from", item=str(RENT), account="1", month="2028-09", day="10", weekend="none", yen="700")
        self.assertEqual(self.amounts(RENT)["2028-11"], 77)
        fields = dict(await self.setting(RENT, 900, {}), id=self.column(RENT)["sections"][-1]["id"])
        told = await self.send("check", then="rule", **fields)
        self.assertIn("2028年11月", " ".join(told["lines"]))
        await self.send("rule", **fields)
        found = self.amounts(RENT)  # Fails on a second row in one month.
        self.assertEqual((found["2028-10"], found["2028-11"], found["2028-12"]), (900, 77, 900))
        await self.send("rule", **fields, align="1")
        self.assertEqual(self.amounts(RENT)["2028-11"], 900)

    async def test_from_a_month_outside_the_setting(self):
        """After it was stopped, or before it begins, the page shows no setting. So its amounts are not asked for or kept."""
        for base, extra in ((100, {}), (100, {6: 50}), (None, {3: 50, 6: 50})):
            for change, month in (("stop", "2027-06"), ("stop", "2027-07"), ("late", "2027-06"), ("late", "2027-07")):
                with self.subTest(base=base, extra=extra, change=change, month=month):
                    with open_database(self.db, today=TODAY) as db, db:
                        for table in ("flows", "recurrences", "last_edit"):
                            db.execute(f"DELETE FROM {table}")
                    await self.page()
                    await self.decide(RENT, base, extra, since="2027-01" if change == "stop" else "2028-01")
                    if change == "stop":
                        await self.send("stop", item=str(RENT), account="1", since="2027-05")
                    self.assertFalse([s for s in self.column(RENT)["sections"] if s["start"] <= month <= (s["end"] or "9999")])
                    fields = dict(item=str(RENT), account="1", month=month, day="10", weekend="none", yen="200")
                    before = self.amounts(RENT)
                    lines = " ".join((await self.send("check", then="from", **fields))["lines"])
                    await self.send("from", **fields)
                    found = self.amounts(RENT)
                    self.assertEqual(found[month], 200)
                    self.assertEqual({m: v for m, v in found.items() if m < month}, {m: v for m, v in before.items() if m < month})
                    new = next(s for s in self.column(RENT)["sections"] if s["start"] == month)
                    self.assertEqual((new["mode"], new["extra"], new["yen"]), ("", {}, "200"))
                    if change == "late":
                        self.assertIn("置き換わります", lines)

    async def test_align_does_not_bring_back_a_payment_beside_a_typed_one(self):
        """The payment was taken out and another amount typed instead: that month stays with one."""
        for item, stopped in ((RENT, False), (CARD, True)):
            with self.subTest(stopped=stopped):
                await self.page()
                await self.decide(item, 100, {})
                await self.send("from", item=str(item), account="1", month="2028-01", day="10", weekend="none", yen="110")
                await self.send("exclude", id=self.column(item)["months"]["2027-03"][0]["id"])
                await self.send("plan", item_id=str(item), account_id="1", kind="expense", day="2027-03-20", yen="150")
                if stopped:
                    await self.month(item, "2027-05", "77")
                    await self.send("stop", item=str(item), account="1", since="2027-01")
                fields = dict(await self.setting(item, 120, {}), align="1")
                if stopped:
                    fields["since"] = "2027-01"
                told = " ".join((await self.send("check", then="rule", **fields))["lines"])
                self.assertEqual("2027年3月" in told and "変えません" in told, not stopped)
                await self.send("rule", **fields)
                found = self.amounts(item)  # Fails on a second payment in one month.
                self.assertEqual((found["2027-02"], found["2027-03"], found["2027-04"]), (120, 120 if stopped else 150, 120))

    async def test_changed_months_of_a_stopped_setting(self):
        for extra in ({4: 300}, {5: 300}):
            for align in ({}, {"align": "1"}):
                with self.subTest(extra=extra, align=align):
                    item = {(4, 0): RENT, (4, 1): SALARY, (5, 0): CARD, (5, 1): BONUS}[min(extra), len(align)]
                    await self.page()
                    await self.decide(item, 400, {})
                    await self.send("from", item=str(item), account="1", month="2027-06", day="10", weekend="none", yen="500")
                    await self.month(item, "2028-04", "77")
                    with open_database(self.db, today=TODAY) as db, db:
                        db.execute("UPDATE flows SET memo='理由' WHERE item_id=? AND forecast_yen=77", (item,))
                        db.execute("DELETE FROM last_edit")
                    await self.page()
                    await self.send("stop", item=str(item), account="1", since="2027-01")
                    before = self.amounts(item)
                    self.assertEqual(before, {"2028-04": 77})
                    fields = dict(await self.setting(item, None, extra), since="2027-01", **align)
                    told = " ".join((await self.send("check", then="rule", **fields))["lines"])
                    await self.send("rule", **fields)
                    want = self.want(None, extra)
                    if not align:
                        self.assertIn("個別に変更した 1か月（2028年4月）は変えません", told)
                        want["2028-04"] = 77
                    else:
                        self.assertNotIn("変えません。 個別", told)
                        self.assertIn("4月（2028年）：77円 → " + ("300円" if 4 in extra else "－"), told)
                    self.assertEqual(self.amounts(item), want)
                    with open_database(self.db, today=TODAY) as db:
                        self.assertEqual(db.execute("SELECT count(*) FROM flows WHERE item_id=? AND memo='理由'", (item,)).fetchone()[0], 1)
                    await self.send("undo")
                    self.assertEqual(self.amounts(item), before)

    async def test_only_some_months_takes_the_others_out(self):
        self.add(*((RENT, f"2027-{m:02}-10", 100 + m) for m in range(1, 13)))
        await self.page()
        told = await self.decide(RENT, None, {6: 900})
        self.assertTrue(any(line.endswith("→ －") for line in told["lines"]))
        self.assertEqual(self.amounts(RENT), self.want(None, {6: 900}))
        self.assertEqual(self.column(RENT)["unset"], ["2026-12"])  # Before the setting begins.

    async def test_a_month_changed_alone_stays_until_it_is_aligned(self):
        await self.page()
        await self.decide(RENT, 400, {})
        row = self.column(RENT)["months"]["2028-07"][0]
        await self.send("plan", id=row["id"], day="2028-07-12", yen="77")
        fields = await self.setting(RENT, 400, {7: 100})
        told = await self.send("check", then="rule", **fields)
        self.assertEqual(told["kept"], 1)
        self.assertTrue(any("2028年7月" in line and "変えません" in line for line in told["lines"]))
        await self.send("rule", **fields)
        self.assertEqual(self.amounts(RENT), self.want(400, {7: 100}) | {"2028-07": 77})
        await self.send("rule", **await self.setting(RENT, 400, {7: 100}), align="1")
        self.assertEqual(self.amounts(RENT), self.want(400, {7: 100}))
        # Also in a month that is not chosen any more.
        row = self.column(RENT)["months"]["2028-07"][0]
        await self.send("plan", id=row["id"], day="2028-07-12", yen="77")
        await self.decide(RENT, None, {6: 9})
        self.assertEqual(self.amounts(RENT), self.want(None, {6: 9}) | {"2028-07": 77})

    async def test_one_payment_typed_into_another_month_stays(self):
        await self.page()
        await self.decide(RENT, None, {6: 900})
        await self.send("plan", item_id=str(RENT), account_id="1", kind="expense", day="2027-03-05", yen="55")
        await self.decide(RENT, None, {6: 950})
        self.assertEqual(self.amounts(RENT), self.want(None, {6: 950}) | {"2027-03": 55})

    async def later(self, month, yen, status=200, **more):
        return await self.send("from", item=str(RENT), account="1", month=month, day="10", weekend="none", yen=yen,
                               **more, status=status)

    async def test_from_a_month_on(self):
        await self.page()
        await self.decide(RENT, 400, {1: 300, 7: 500})
        await self.later("2027-07", "800", status=422)  # Which of the two is not guessed.
        await self.later("2027-07", "800", part="extra")
        new = self.want(400, {1: 300, 7: 800}, first="2027-07")
        self.assertEqual(self.amounts(RENT), self.want(400, {1: 300, 7: 500}, last="2027-06") | new)
        await self.later("2028-01", "450", part="base")
        self.assertEqual(self.amounts(RENT), self.want(400, {1: 300}, last="2027-06")
                         | self.want(400, {1: 300, 7: 800}, "2027-07", "2027-12") | self.want(450, {1: 300, 7: 800}, "2028-01"))
        await self.later("2028-07", "", part="extra")  # No more in July.
        self.assertEqual(self.amounts(RENT)["2028-07"], 450)
        await self.send("undo")
        self.assertEqual(self.amounts(RENT)["2028-07"], 1250)

    async def test_from_a_month_on_only_some(self):
        await self.page()
        await self.decide(RENT, None, {6: 900, 12: 950})
        await self.later("2027-12", "1000")
        await self.later("2028-03", "30")
        self.assertEqual(self.amounts(RENT), {"2027-06": 900, "2027-12": 1000, "2028-03": 30, "2028-06": 900, "2028-12": 1000})

    async def test_an_earlier_setting_takes_the_place_of_a_later_one(self):
        """No row of the later rule is left over in a month that is not paid any more."""
        await self.page()
        await self.decide(RENT, None, {6: 900})
        await self.later("2028-06", "950")
        ids = [s["id"] for s in self.column(RENT)["sections"]]
        self.assertEqual(len(ids), 2)
        await self.send("rule", **(await self.setting(RENT, 400, {}) | {"id": ids[1]}))
        self.assertEqual(len([m for m in self.amounts(RENT) if m >= "2028-06"]), 7)
        await self.later("2027-06", "800")
        self.assertEqual(self.amounts(RENT), {"2027-06": 800, "2028-06": 800})

    async def test_stop_loosen_and_delete(self):
        await self.page()
        await self.decide(RENT, None, {6: 900})
        await self.send("irregular", item=str(RENT), account="1")
        self.assertEqual(self.amounts(RENT), self.want(None, {6: 900}))
        self.assertEqual(self.column(RENT)["unset"], [])  # The user had chosen that nothing is paid in them.
        await self.send("undo")
        told = await self.send("check", then="delete", item=str(RENT), account="1")
        self.assertEqual(told["blocked"], "2027年6月、2028年6月")
        await self.send("stop", item=str(RENT), account="1", since="2028-01")
        self.assertEqual(self.amounts(RENT), {"2027-06": 900})

    async def test_refused(self):
        await self.page()
        for fields in (dict(base=None, extra={}, mode="="), dict(base=400, extra={1: 1}, mode="x"),
                       dict(base=None, extra={6: "-5"}), dict(base=400, extra={6: "1.5"}), dict(base=None, extra={6: 1}, mode="+")):
            await self.send("rule", **await self.setting(RENT, **fields), status=422)
        await self.decide(RENT, 400, {1: 0, 2: ""}, mode="+")
        self.assertEqual(self.column(RENT)["rule"]["mode"], "")

    # Rows that came from a sheet.
    def sheet(self, item, extra, base=0, skip=()):
        self.add(*((item, f"{m}-10", yen) for m, yen in self.want(base, extra).items() if m not in skip))
        with open_database(self.db, today=TODAY) as db, db:
            db.execute("DELETE FROM last_edit")

    async def test_bundle(self):
        for item, base, extra in ((RENT, 400, {1: 300, 7: 500}), (SALARY, None, {6: 3000, 12: 3500})):
            self.sheet(item, extra, base)
            await self.page()
            before = {k: v for k, v in self.cells(item).items() if v}
            self.assertTrue(self.column(item)["bundle"])
            told = await self.send("check", then="bundle", item=str(item), account="1")
            self.assertIn("日付と金額は変わりません。", " ".join(told["lines"]))
            await self.send("bundle", item=str(item), account="1")
            self.assertEqual({k: v for k, v in self.cells(item).items() if v}, before)
            self.assertEqual(self.amounts(item), self.want(base, extra))
            self.assertEqual(self.column(item)["rule"]["extra"], {str(m): str(v) for m, v in extra.items()})
            self.assertFalse(self.column(item)["bundle"])
            await self.send("undo")
            self.assertTrue(self.column(item)["bundle"])
            self.assertIsNone(self.column(item)["rule"])

    async def test_bundle_tells_when_the_rows_do_not_show_what_happens_on_a_holiday(self):
        self.sheet(SALARY, {2: 200, 3: 300})  # No 10th of these is a holiday.
        self.sheet(BONUS, {6: 3000, 12: 3500})
        await self.page()
        for item, note in ((SALARY, True), (BONUS, False)):
            told = " ".join((await self.send("check", then="bundle", item=str(item), account="1"))["lines"])
            self.assertEqual("「そのままの日」にします" in told, note, told)

    async def test_bundle_goes_on_in_the_years_that_were_added(self):
        """The rows end with the sheet. The year added since then waits for its amounts, and gets them only if asked."""
        from planner import horizon
        self.sheet(RENT, {1: 300, 7: 500}, 400)
        self.sheet(SALARY, {6: 3000, 12: 3500})
        self.sheet(BONUS, {6: 30, 12: 35})
        horizon.extend(self.db, TODAY)
        await self.page()
        await self.send("unused", item=str(BONUS), account="1", month="2029-06")
        self.assertFalse(self.column(BONUS)["bundle"])  # The user has decided about that year.
        for item, base, extra in ((RENT, 400, {1: 300, 7: 500}), (SALARY, None, {6: 3000, 12: 3500})):
            before = self.amounts(item)
            told = " ".join((await self.send("check", then="bundle", item=str(item), account="1"))["lines"])
            self.assertIn("金額が未定の", told)
            self.assertIn("6月（2029年）：未定 → 3,000円" if item == SALARY else "1月（2029年）：未定 → 700円", told)
            await self.send("bundle", item=str(item), account="1")
            self.assertEqual(self.amounts(item), before | {m.replace("2028", "2029"): v for m, v in before.items() if m > "2028"})
            self.assertFalse([m for m in self.column(item)["unset"] if m > "2027"])
            await self.send("undo")
            self.assertEqual(self.amounts(item), before)

    async def test_bundle_is_not_offered_when_it_is_not_sure(self):
        self.sheet(RENT, {7: 500}, 400, skip=("2028-07",))  # A month is missing.
        self.sheet(SALARY, {6: 3000}, skip=("2028-06",))  # Seen once only.
        self.add(*((CARD, f"{y}-{m:02}-10", 100 * m + y) for y in (2027, 2028) for m in range(1, 13)))
        await self.page()
        for item in (RENT, SALARY, CARD):
            self.assertFalse(self.column(item)["bundle"])
            await self.send("bundle", item=str(item), account="1", status=422)

    async def test_history(self):
        await self.page()
        await self.decide(RENT, 400, {1: 300})
        async with self.client() as client:
            response = await client.get("/history")
        self.assertIn("毎月＋加算（1月 300円）", re.sub("<[^>]+>", "", response.text))


for name in [n for n in dir(Items) if n.startswith("test_")]:
    setattr(SomeMonths, name, None)
del Items
