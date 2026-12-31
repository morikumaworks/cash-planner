"""ASGI tests and a reproducible monthly response measurement."""
from contextlib import closing

import hashlib
import json
from html import unescape
from datetime import date, timedelta
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
from time import perf_counter
import unittest
from urllib.parse import parse_qs, urlencode, urlsplit
from unittest.mock import patch

import httpx

from tests.planner.flow_fixture import set_months
from planner import calculate
from planner.db import open_database
from planner.loading import load_planner_data
from planner.seed import seed_database
from planner.web import create_app
from planner.web_view import balance_text
from tests.planner.timing import quiet


TODAY = date(2026, 11, 24)
BASE_URL = "http://127.0.0.1:8896"


def seed_large_database(db):
    seed_database(db, today=TODAY)
    first = date(2026, 1, 1)
    days = (date(2029, 1, 1) - first).days
    with open_database(db) as connection:
        connection.execute("DELETE FROM subscription_billing")
        connection.execute("DELETE FROM flows")
        connection.execute("DELETE FROM balance_adjustments")
        connection.execute(
            """UPDATE accounts SET active_from = '2026-01-01', active_to = NULL,
               opening_on = '2026-01-01', opening_yen = 1000000"""
        )
        rows = []
        for index in range(10_000):
            day = first + timedelta(days=index * days // 10_000)
            account_id = index % 4 + 1
            kind, item_id = ("income", 1) if index // 4 % 2 == 0 else ("expense", 4)
            rows.append((kind, item_id, account_id, day.isoformat(), 1000))
        connection.executemany(
            """INSERT INTO flows (kind, item_id, account_id, forecast_on, forecast_yen)
               VALUES (?, ?, ?, ?, ?)""",
            rows,
        )
        set_months(connection)


class PlannerWebTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = Path(temporary.name) / "fictional.sqlite"

    def client(self, *, today=TODAY, **kwargs):
        app = create_app(self.db, today=today, **kwargs)
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)

    def assert_headers(self, response):
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        csp = response.headers["content-security-policy"]
        self.assertIn("default-src 'self'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertIn("script-src 'self'", csp)
        self.assertIn("connect-src 'self'", csp)
        self.assertIn("object-src 'none'", csp)
        self.assertIn("base-uri 'none'", csp)
        self.assertNotIn("'unsafe-eval'", csp)
        self.assertIn("form-action 'self'", csp)
        self.assertNotIn("'unsafe-inline'", csp)

    async def test_tabs_initial_controls_and_legacy_routes(self):
        seed_database(self.db, today=TODAY)
        views = {
            "/": ("見通し", {"chart", "waiting"}),
            "/table": ("資金計画", {"sheet"}),
            "/daily": ("日ごと", {"daily", "monthly", "waiting"}),
            "/overview": ("全体", {"chart", "minimum", "waiting"}),
            "/items": ("収入・支出", set()),
            "/recurrences": ("収入・支出", set()),  # A list below that page, not a tab of its own.
            "/settings": ("設定", {"items-heading", "excluded-heading"}),
        }
        all_regions = set().union(*(regions for _, regions in views.values()))
        async with self.client() as client:
            for path, (label, regions) in views.items():
                with self.subTest(path=path):
                    response = await client.get(path)
                    self.assertEqual(response.status_code, 200)
                    self.assert_headers(response)
                    html = response.text
                    self.assertEqual(all_regions & set(re.findall(r'id="([^"]+)"', html)), regions)
                    self.assertEqual(html.count(" data-tab"), 7)
                    self.assertEqual(re.findall(r'aria-current="page">([^<]+)', html), [label])
                    self.assertEqual("定期を登録" in html, path == "/recurrences")
                    if path == "/daily":
                        links = re.findall(r"<a\b[^>]*>", html)
                        buttons = re.findall(r"<button\b[^>]*>", html)
                        self.assertEqual(sum('class="cell-fallback"' not in link for link in links), 14)
                        self.assertEqual(sum('class="cell-action"' in button for button in buttons), 73)
                        # Four dialog actions remain hidden until the dialog opens, and one is in the menu.
                        self.assertEqual(sum('class="cell-action"' not in button for button in buttons), 9)
                        self.assertEqual(html.count("↶ 元に戻す"), 1)
                        month_nav = html.split('aria-label="表示月"', 1)[1].split("</nav>", 1)[0]
                        self.assertEqual(len(re.findall(r"<a\b", month_nav)), 2)
                        self.assertEqual(html.count(">前月</a>"), 1)
                        self.assertEqual(html.count(">翌月</a>"), 1)
                        self.assertIn('<span aria-hidden="true">-</span><span class="sr-only">残高不明</span>', html)
                        self.assertIn('<span class="sr-only">期間外</span></span>', html)
            for old, new in (("/edit/recurrences", "/recurrences"),
                             ("/?month=2026-12&account=3&span=6", "/overview?month=2026-12&account=3&span=6"),
                             ("/?month=2026-12&days=all", "/daily?month=2026-12&days=all"),
                             ("/?month=2026-12&account=3&view=month", "/daily?month=2026-12&account=3&view=month")):
                response = await client.get(old)
                self.assertEqual(response.status_code, 303)
                self.assertEqual(response.headers["location"], new)

    async def test_month_rows_and_summaries(self):
        seed_database(self.db, today=TODAY)
        with open_database(self.db) as connection:
            connection.execute("UPDATE accounts SET name = '<script>fictional</script>' WHERE id = 1")
            connection.execute("UPDATE items SET name = '<b>fictional</b>' WHERE id = 8")
            # An additional same-day expense makes the breakdown expandable.
            connection.execute(
                """INSERT INTO flows (kind, item_id, account_id, forecast_on, forecast_yen)
                   VALUES ('expense', 8, 1, '2026-11-23', 1234)"""
            )
            set_months(connection)
        before = hashlib.sha256(self.db.read_bytes()).digest()
        async with self.client() as client:
            response = await client.get("/daily?days=all")
            december = await client.get("/daily?month=2026-12&days=all")
            shortage = await client.get("/daily?month=2027-02&days=all")
            css = await client.get("/static/planner.css")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(december.status_code, 200)
        self.assertEqual(css.status_code, 200)
        self.assertIn("position: sticky", css.text)
        self.assertIn("prefers-color-scheme: dark", css.text)
        self.assertIn("table tbody, table tfoot { font-weight: normal; }", css.text)
        self.assertIn("table tbody :is(th, strong, b)", css.text)
        self.assertIn(".daily .boundary > * { border-top: 2px", css.text)
        self.assertNotIn(".daily .changed { font-weight:", css.text)
        self.assertNotIn(".balance-start", css.text)
        self.assertEqual(response.text.count('class="total-row"'), 1)
        self.assertRegex(css.text, r"\.table-scroll\s*\{[^}]*max-width: 100%;[^}]*overflow: auto")
        self.assert_headers(response)
        self.assert_headers(css)
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).digest(), before)

        html = response.text
        for expected in (
            "2026年11月", "2026-11-24", "2028-12-31", "架空データ", "日ごとの一覧",
            "仮", "なし", "期間外", "残高不明", 'id="cell-2026-11-23-expense"', "2件の内訳",
            "生活資金合計", "<p>仮 2件</p>", "今日の月", "/daily?month=2026-10", "/daily?month=2026-12",
            "&lt;script&gt;fictional&lt;/script&gt;",
        ):
            self.assertIn(expected, html)
        self.assertNotIn("<script>", html)
        self.assertIn('content="width=device-width, initial-scale=1"', html)
        self.assertTrue(all(url.startswith("/") and not url.startswith("//")
                            for url in re.findall(r'\b(?:href|src)="([^"]+)"', html)))
        self.assertNotIn("<b>fictional</b>", html)
        self.assertNotRegex(html + december.text, r'class="category">(?:実績|予測)')
        self.assertNotRegex(html, r'<script(?! src="/static/)|<style\b|\s(?:style|on\w+)="')
        self.assertIn("下限割れ", shortage.text)
        self.assertIn(" → ", december.text)
        self.assertRegex(html, r'boundary">\s*<th scope="row"><time datetime="2026-11-25"')
        self.assertRegex(html, r'weekend ">\s*<th scope="row"><time datetime="2026-11-28"')

        data = load_planner_data(self.db, today=TODAY)
        self.assertTrue(data.fictional)
        for month, length, body in ((11, 30, html), (12, 31, december.text)):
            start, end = date(2026, month, 1), date(2026, month, length)
            plan = calculate(data.accounts, data.flows, data.adjustments, today=TODAY,
                             display_start=start, plan_end=end)
            daily = body.split('id="daily-table"', 1)[1].split("</table>", 1)[0]
            html_rows = re.findall(r'<time datetime="([^"]+)"', daily)
            self.assertEqual(html_rows, [day.isoformat() for day in plan.cells])
            for day, cells in plan.cells.items():
                row = daily.split(f'<time datetime="{day}">', 1)[1].split("</tr>", 1)[0]
                row = re.sub(r'<span class="sr-only">[^<]*</span>', "", row)
                row = row.replace('<span aria-hidden="true">-</span>', '-')
                rendered = re.findall(r'<span class="(?:un)?changed">([^<]*)', row)
                expected = [
                    f"{cell.balance.yen:,}" if cell.balance.status == "known"
                    else {"outside": "", "unknown": "-"}[cell.balance.status]
                    for account_id, cell in cells.items() if start in plan.account_months[account_id]
                ]
                self.assertEqual([value.strip() for value in rendered], expected, day)
            for account in data.accounts:
                summary = plan.account_months[account.id].get(start)
                if summary and summary.minimum_on:
                    self.assertIn(f'{summary.minimum.yen:,}<small class="amount-note">{summary.minimum_on}</small>', body)
            # Only planning accounts contribute to the living-funds total.
            living_ids = {account.id for account in data.accounts if account.planning}
            legs = [leg for cells in plan.cells.values() for id_, cell in cells.items()
                    if id_ in living_ids for leg in cell.legs]
            income = sum(leg.yen for leg in legs if leg.kind == "income")
            expense = -sum(leg.yen for leg in legs if leg.kind == "expense")
            living_summary = body.split('id="monthly-table"', 1)[1].split('scope="row">生活資金合計</th>', 1)[1].split("</tr>", 1)[0]
            self.assertEqual(
                re.findall(r'<td class="amount">([^<]*)</td>', living_summary)[-3:],
                [f"{value:,}" for value in (income, expense, income - expense)],
            )

    async def test_moving_days_gaps_and_balance_emphasis(self):
        self.populate_transfer_case(100, [
            ("expense", 2, 2, "2026-11-26", 30),
            ("income", 1, 1, "2026-11-29", 80),
        ], adjustments=True)
        async with self.client() as client:
            moving = await client.get("/daily")
            all_days = await client.get("/daily?days=all")
        self.assertEqual(moving.status_code, 200)
        self.assertEqual(all_days.status_code, 200)

        def daily(body):
            return body.split('id="daily-table"', 1)[1].split("</table>", 1)[0]

        table = daily(moving.text)
        full_table = daily(all_days.text)
        self.assertEqual(re.findall(r'<time datetime="([^"]+)"', table), [
            "2026-11-23", "2026-11-24", "2026-11-26", "2026-11-29",
        ])
        self.assertEqual(re.findall(r'>([^<>]+ 動きなし)</td>', table),
                         ["11/1〜22 動きなし", "11/25 動きなし", "11/27〜28 動きなし", "11/30 動きなし"])
        self.assertIn('class="gap boundary"', table)
        self.assertNotIn("動きなし", full_table)
        self.assertEqual(len(re.findall(r'<time datetime=', full_table)), 30)

        for day in (23, 24, 26, 29):
            marker = f'<time datetime="2026-11-{day}">'
            sparse_row = table.split(marker, 1)[1].split("</tr>", 1)[0]
            full_row = full_table.split(marker, 1)[1].split("</tr>", 1)[0]
            self.assertEqual(re.sub(r'class="(?:un)?changed"', "", sparse_row.replace("days=moving", "days=all")),
                             re.sub(r'class="(?:un)?changed"', "", full_row))
        first = table.split('datetime="2026-11-23"', 1)[1].split("</tr>", 1)[0]
        today = table.split('datetime="2026-11-24"', 1)[1].split("</tr>", 1)[0]
        later = table.split('datetime="2026-11-26"', 1)[1].split("</tr>", 1)[0]
        self.assertIn('<span class="changed"><span class="sr-only">期間外</span></span>', first)
        self.assertIn('<span class="changed">0</span>', today)
        self.assertIn('<span class="unchanged">600</span>', later)
        self.assertIn('<span class="changed">-30</span>', later)

    async def test_today_without_activity(self):
        self.populate_transfer_case(100, [])
        async with self.client() as client:
            response = await client.get("/daily")
            overview = await client.get("/overview")
        self.assertEqual(response.status_code, 200)
        html = response.text
        self.assertIn("<strong>今日</strong>", html)
        self.assertIn("11/1〜23 動きなし", html)
        self.assertIn("11/25〜30 動きなし", html)
        self.assertIn('aria-current="true">口座A</a>', overview.text)
        minimum = self.table_rows(overview.text.split('class="table-scroll minimums"', 1)[1].split("</table>", 1)[0])
        self.assertEqual(minimum, [
            ["口座", "2026年"], ["11月", "12月"],
            ["口座A", "100", "100"],
            ["口座B", "0", "0"],
            ["口座C", "0", "0"],
            ["生活資金合計", "100", "100"],
        ])

    async def test_month_edges_today_and_zero_amount_day(self):
        self.populate_transfer_case(100, [("expense", 2, 2, "2026-11-25", 30)])
        with open_database(self.db, today=TODAY) as connection:
            connection.execute(
                "UPDATE flows SET actual_state = 'none', actual_on = forecast_on, actual_yen = 0"
            )
        async with self.client(today=date(2026, 11, 30)) as client:
            last = await client.get("/daily")
            following = await client.get("/daily?month=2026-12")
        async with self.client(today=date(2026, 12, 1)) as client:
            first = await client.get("/daily")
        for response in (last, following, first):
            self.assertEqual(response.status_code, 200)
        self.assertRegex(last.text, r'datetime="2026-11-30"[^<]*>[^<]+</time>\s*<strong>今日')
        self.assertIn('<span class="category">なし</span></span> <span class="amount">0</span>', last.text)
        self.assertIn('datetime="2026-11-25"', last.text)
        self.assertIn('class="gap boundary"', following.text)
        self.assertIn("12/1〜31 動きなし", following.text)
        self.assertRegex(first.text, r'datetime="2026-12-01"[^<]*>[^<]+</time>\s*<strong>今日')
        self.assertIn("12/2〜31 動きなし", first.text)

    async def test_selection_navigation_and_monthly_minimums(self):
        seed_database(self.db, today=TODAY)
        data = load_planner_data(self.db, today=TODAY)
        plan = calculate(data.accounts, data.flows, data.adjustments, today=TODAY,
                         display_start=TODAY.replace(day=1), plan_end=data.plan_end)
        async with self.client() as client:
            legacy = await client.get("/?account=3&span=6&days=all&month=2026-12")
            self.assertEqual(legacy.status_code, 303)
            self.assert_headers(legacy)
            self.assertTrue(legacy.headers["location"].startswith("/overview?"))
            response = await client.get(legacy.headers["location"])
            html = response.text
            tab = re.search(r'<a [^>]*href="([^"]+)"[^>]*>3か月</a>', html)
            switched = await client.get(unescape(tab[1]))
            month_link = re.search(r'<a [^>]*href="([^"]+)"[^>]*title="2028年12月"', html)
            selected_month = await client.get(unescape(month_link[1]))
        self.assertEqual(response.status_code, 200)
        self.assertIn("みほん銀行の日末残高（2026-11-24 ～ 2027-05-24）", html)
        for label in ("みほん銀行", "6か月"):
            self.assertIn(f'aria-current="true">{label}</a>', html)
        self.assertIn('aria-current="true">3か月</a>', switched.text)
        self.assertIn('aria-current="true">みほん銀行</a>', switched.text)
        self.assertIn('aria-pressed="true">全日</button>', selected_month.text)
        self.assertIn('<h1 id="month-title">2028年12月', selected_month.text)
        self.assertIn('<span class="sr-only">残高不明</span>', html)
        for expected in ('<title id=', '<desc id=', 'class="registered-line"',
                         'class="floor-line"', 'class="zero-line"'):
            self.assertIn(expected, html)
        self.assertNotIn('id="daily"', html)
        self.assertNotIn('id="minimum"', selected_month.text)
        self.assertIn("account=3", unescape(month_link[1]))
        self.assertIn("span=6", unescape(month_link[1]))

        body = html.split('class="table-scroll minimums"', 1)[1].split("</table>", 1)[0]
        rendered = self.table_rows(body)
        months = list(plan.monthly_cash_flow)
        self.assertEqual(rendered[0], ["口座", "2026年", "2027年", "2028年"])
        self.assertEqual(rendered[1], [f"{month.month}月" for month in months])
        self.assertEqual(re.findall(r'<colgroup span="(\d+)">', body), ["1", "2", "12", "12"])
        self.assertEqual(re.findall(r'colspan="(\d+)"', body), ["2", "12", "12"])
        for row, (name, summaries, below, status) in zip(rendered[2:], [
            (data.account_names[account.id], plan.account_months[account.id],
             plan.below_floor[account.id], "期間外")
            for account in data.accounts if plan.account_months[account.id]
        ] + [("生活資金合計", plan.living_funds_months, (), "対象なし")], strict=True):
            below_months = {day.replace(day=1) for day in below}
            expected = [
                (("▼ " if month in below_months else "") +
                 (balance_text(summaries[month].minimum) if month in summaries else status))
                .replace("残高不明", "-").replace("期間外", "")
                for month in months[1:]
            ]
            self.assertEqual([row[0], *row[2:]], [name, *expected])

    async def test_overview_layout_and_period_specific_accounts(self):
        seed_database(self.db, today=TODAY)
        with open_database(self.db) as connection:
            connection.execute(
                """INSERT INTO accounts (code, name, active_from, active_to, planning)
                   VALUES ('future', '将来の口座', '2027-04-30', '2027-04-30', 0)"""
            )
        async with self.client() as client:
            response = await client.get("/overview?account=6&span=3")
            longer = await client.get("/overview?account=6&span=6")
            monthly = await client.get("/daily")
            historical = await client.get("/daily?month=2026-09&days=all")
            css = await client.get("/static/planner.css")
            invalid = await client.get("/overview?account=6&span=4")
        self.assertEqual((response.status_code, longer.status_code, historical.status_code,
                          css.status_code, invalid.status_code), (200, 200, 200, 200, 400))
        self.assert_headers(response)
        self.assert_headers(invalid)
        html = response.text
        self.assertLess(monthly.text.index('id="waiting"'), monthly.text.index('id="daily"'))
        self.assertIn('prefers-color-scheme: dark', css.text)
        self.assertIn('summary:focus-visible', css.text)
        self.assertNotRegex(html, r'<script(?! src="/static/)|<style\b|\s(?:style|on\w+)="|(?:href|src)="(?:https?:)?//')
        chart = html.split('<section class="chart-panel"', 1)[1].split("</section>", 1)[0]
        self.assertEqual(chart.count('class="segments"'), 2)
        self.assertNotIn('将来の口座', chart)
        self.assertNotIn('旧口座', chart)
        self.assertIn('表示期間外の口座 2件は省略', chart)
        longer_tabs = longer.text.split('aria-label="口座"', 1)[1].split('</nav>', 1)[0]
        self.assertIn('aria-current="true">将来の口座</a>', longer_tabs)
        minimum = html.split('id="minimum-heading"', 1)[1].split("</section>", 1)[0]
        daily = monthly.text.split('id="daily-heading"', 1)[1]
        self.assertIn('将来の口座', minimum)
        self.assertNotIn('旧口座', minimum)
        self.assertIn('表示期間外の口座 1件は省略', minimum)
        self.assertNotIn('将来の口座', daily)
        self.assertNotIn('旧口座', daily)
        self.assertIn('表示期間外の口座 2件は省略', daily)
        historical_daily = historical.text.split('id="daily-table"', 1)[1].split('</table>', 1)[0]
        self.assertIn('旧口座<br>日末残高', historical_daily)
        self.assertIn('期間外', historical_daily)

    def populate_transfer_case(self, opening_a, events, *, rounding=1, adjustments=False, ack=None):
        with open_database(self.db, today=TODAY) as connection:
            connection.execute(
                "UPDATE settings SET plan_end_month = '2026-12', round_unit_yen = ?",
                (rounding,),
            )
            connection.executemany(
                """INSERT INTO accounts
                   (code, name, active_from, active_to, planning, opening_on, opening_yen)
                   VALUES (?, ?, ?, '2026-12-04', ?, '2026-11-24', ?)""",
                [("a", "口座A", "2026-11-24", 1, opening_a),
                 ("b", "口座B", "2026-11-24", 1, 0),
                 ("c", "口座C", "2026-11-23" if adjustments else "2026-11-24",
                  int(not adjustments), 200 if adjustments else 0)],
            )
            connection.execute(
                """INSERT INTO transfer_routes (from_account_id, to_account_id, priority, lead_days, enabled)
                   VALUES (1, 2, 1, 1, 1)"""
            )
            connection.executemany(
                "INSERT INTO items (code, name, kind, active_from) VALUES (?, ?, ?, '2026-11-23')",
                [("income", "入金", "income"), ("expense", "出金", "expense")],
            )
            connection.executemany(
                """INSERT INTO flows (kind, item_id, account_id, forecast_on, forecast_yen)
                   VALUES (?, ?, ?, ?, ?)""", events,
            )
            set_months(connection)
            if adjustments:
                connection.executemany(
                    """INSERT INTO balance_adjustments
                       (account_id, on_date, observed_yen, delta_yen, discrepancy_ack_yen)
                       VALUES (?, ?, ?, ?, ?)""",
                    [(1, "2026-11-24", 90, 500, ack), (3, "2026-11-23", 123, -7, None)],
                )

    @staticmethod
    def table_rows(html):
        html = re.sub(r'<a class="cell-fallback".*?</a>', "", html, flags=re.S)
        html = re.sub(r'<span class="sr-only">[^<]+</span>', "", html)
        return [
            [" ".join(re.sub(r"<[^>]+>", " ", cell).split()) for cell in
             re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", row, re.S)]
            for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", html, re.S)
        ]

    async def test_example_6_recovery_and_hand_calculated_month(self):
        self.populate_transfer_case(-400, [
            ("expense", 2, 2, "2026-11-25", 30),
            ("income", 1, 3, "2026-11-24", 40),
        ], adjustments=True, ack=10)
        async with self.client() as client:
            response = await client.get("/daily?days=all")
            overview = await client.get("/overview")
        self.assertEqual(response.status_code, 200)
        html = response.text
        daily = self.table_rows(html.split('id="daily-table"', 1)[1].split("</table>", 1)[0])
        monthly = self.table_rows(html.split('id="monthly-table"', 1)[1].split("</table>", 1)[0])
        self.assertEqual(daily[0], ["日付", "収入", "支出", "資金移動", "口座A 日末残高",
                                    "口座B 日末残高", "口座C 日末残高"])
        self.assertEqual(daily[23], ["23日（月）", "—", "—", "—", "", "",
                                     "- 残高合わせ -7"])
        self.assertEqual(daily[24], ["24日（火） 今日", "入金（口座C） 仮 40", "—", "—",
                                     "100 残高合わせ +500",
                                     "0", "240"])
        self.assertEqual(daily[25], ["25日（水）", "—", "出金（口座B） 30", "—", "100",
                                     "-30 下限割れ", "240"])
        async with self.client() as client:
            detail = await client.get("/edit/cell:balance:2026-11-24:1")
            unknown = await client.get("/edit/cell:balance:2026-11-23:3")
        self.assertIn("観測額 90円", detail.text)
        self.assertIn("観測差 +10円", detail.text)
        self.assertIn("観測額 123円", unknown.text)
        self.assertEqual(monthly[0], ["口座", "集計期間", "月末残高", "月内最小", "収入", "支出", "差引"])
        self.assertEqual(monthly[1:], [
            ["口座A", "2026-11-24 ～ 2026-11-30", "100", "100 2026-11-24", "0", "0", "0"],
            ["口座B", "2026-11-24 ～ 2026-11-30", "-30", "-30 2026-11-25", "0", "30", "-30"],
            ["口座C", "2026-11-23 ～ 2026-11-30", "240", "-", "40", "0", "40"],
            ["生活資金合計", "2026-11-24 ～ 2026-11-30", "70", "70 2026-11-25", "0", "30", "-30"],
        ])
        self.assertIn('datetime="2026-11-30"', html)

    async def test_month_minimums(self):
        self.populate_transfer_case(-400, [
            ("expense", 2, 2, "2026-11-25", 30),
            ("income", 1, 3, "2026-11-24", 40),
        ], adjustments=True)
        data = load_planner_data(self.db, today=TODAY)
        november, december = date(2026, 11, 1), date(2026, 12, 1)
        plan = calculate(data.accounts, data.flows, data.adjustments, today=TODAY,
                         display_start=november, plan_end=data.plan_end)
        self.assertEqual([plan.account_months[a][december].minimum.yen for a in (1, 2)], [100, -30])
        async with self.client() as client:
            response = await client.get("/overview")
        self.assertEqual(response.status_code, 200)
        minimum = response.text.split('class="table-scroll minimums"', 1)[1].split("</table>", 1)[0]
        self.assertEqual(self.table_rows(minimum), [
            ["口座", "2026年"], ["11月", "12月"],
            ["口座A", "100", "100"],
            ["口座B", "▼ -30", "▼ -30"],
            ["口座C", "- 仮", "240"],
            ["生活資金合計", "70", "70"],
        ])
        self.assertEqual(minimum.count('rowspan="2"'), 1)
        self.assertIn('class="minimum-mark" aria-hidden="true"></span><span>100</span>', minimum)
        self.assertIn('aria-label="下限割れ">▼</span><span>-30</span>', minimum)
        self.assertEqual(minimum.count('class="amount below"'), 2)
        for removed in ("残高の見方", "今の予定のまま", "候補どおり移動した場合", "候補の影響なし", "▽"):
            self.assertNotIn(removed, minimum)

    async def test_current_month_minimum_boundaries(self):
        self.populate_transfer_case(100, [])
        with open_database(self.db) as connection:
            connection.execute(
                """UPDATE accounts SET active_from = '2026-10-01', opening_on = '2026-11-01',
                   active_to = NULL, floor_yen = 75 WHERE id = 1"""
            )
            connection.execute(
                """UPDATE accounts SET active_from = '2026-11-25', opening_on = '2026-11-25',
                   active_to = '2026-11-28', opening_yen = 5 WHERE id = 2"""
            )
            connection.execute("UPDATE accounts SET active_from = '2026-11-23', planning = 0 WHERE id = 3")
            connection.execute("UPDATE items SET active_from = '2026-11-01'")
            connection.executemany(
                """INSERT INTO flows (kind, item_id, account_id, forecast_on, forecast_yen)
                   VALUES (?, ?, 1, ?, ?)""",
                [("expense", 2, "2026-11-01", 60), ("expense", 2, "2026-11-24", 10),
                 ("income", 1, "2026-11-25", 50)],
            )
            set_months(connection)
            connection.execute(
                """UPDATE flows SET actual_state = 'confirmed', actual_on = forecast_on,
                   actual_yen = 20 WHERE forecast_on = '2026-11-01'"""
            )

        for today, current in (
            (date(2026, 11, 1), ["▼ 70", "5", "-", "70"]),
            (TODAY, ["▼ 70 仮", "5", "-", "70 仮"]),
            (date(2026, 11, 29), ["▼ 70 仮", "5", "-", "70 仮"]),
            (date(2026, 11, 30), ["▼ 70 仮", "5", "-", "70 仮"]),
            (date(2026, 12, 31), ["120", "0", "120"]),
        ):
            with self.subTest(today=today):
                month = today.replace(day=1)
                data = load_planner_data(self.db, today=today)
                plan = calculate(data.accounts, data.flows, data.adjustments, today=today,
                                 display_start=month, plan_end=data.plan_end)
                accounts = [account for account in data.accounts if plan.account_months[account.id]]
                sources = [
                    (data.account_names[account.id], plan.account_months[account.id],
                     {day: cells[account.id].balance for day, cells in plan.cells.items()}, "outside",
                     plan.below_floor[account.id]) for account in accounts
                ] + [("生活資金合計", plan.living_funds_months, plan.living_funds, "no_targets", ())]
                async with self.client(today=today) as client:
                    response = await client.get("/overview")
                    if today == TODAY:
                        for selected in ("2026-10", "2026-12"):
                            other = await client.get(f"/overview?month={selected}")
                            self.assertEqual(other.status_code, 200)
                            self.assertEqual(self.minimum_rows(other.text), self.minimum_rows(response.text))
                self.assertEqual(response.status_code, 200)
                first, headings, *rows = self.minimum_rows(response.text)
                self.assertEqual(first, ["口座", "2026年"])
                self.assertEqual(headings, ["11月", "12月"] if today.month == 11 else ["12月"])
                self.assertEqual([row[1] for row in rows], current)
                for row, (name, summaries, balances, absent, below) in zip(rows, sources, strict=True):
                    self.assertEqual(row[0], name)
                    self.assertEqual(len(row), len(headings) + 1)
                    month_balances = {day: balance for day, balance in balances.items()
                                      if day.replace(day=1) == month and balance.status != absent}
                    whole = self.minimum_from_days(month_balances.values(), absent)
                    summary = summaries.get(month)
                    if month_balances:
                        self.assertEqual(balance_text(summary.minimum).replace("残高不明", "-"), whole)
                        self.assertEqual((summary.first_on, summary.last_on),
                                         (min(month_balances), max(month_balances)))
                    else:
                        self.assertIsNone(summary)
                    mark = "▼ " if any(day.replace(day=1) == month for day in below) else ""
                    self.assertEqual(row[1].removesuffix(" 仮"), mark + whole)
                if today == TODAY:
                    self.assertEqual(plan.account_months[1][month].first_on, month)
                    summary = plan.account_months[2][month]
                    self.assertEqual((summary.first_on, summary.last_on),
                                     (date(2026, 11, 25), date(2026, 11, 28)))
                    self.assertEqual(plan.cells[date(2026, 11, 23)][3].balance.status, "unknown")
                    self.assertEqual(plan.cells[TODAY][3].balance.status, "known")
                if today == data.plan_end:
                    self.assertEqual(plan.living_funds_months[month].last_on, today)

    def minimum_rows(self, html):
        table = html.split('class="table-scroll minimums"', 1)[1].split("</table>", 1)[0]
        return self.table_rows(table)

    @staticmethod
    def minimum_from_days(balances, absent):
        balances = list(balances)
        if not balances:
            return {"outside": "", "no_targets": "対象なし"}[absent]
        if any(balance.yen is None for balance in balances):
            return "-"
        return f"{min(balance.yen for balance in balances):,}"

    async def test_future_records_show_safe_data_error(self):
        self.populate_transfer_case(100, [("expense", 2, 2, "2026-11-25", 30)])
        violations = [
            ("UPDATE flows SET actual_state = 'confirmed', actual_on = '2026-11-25', actual_yen = 876543",
             "UPDATE flows SET actual_state = 'pending', actual_on = NULL, actual_yen = NULL"),
            ("UPDATE flows SET actual_state = 'none', actual_on = '2026-11-25', actual_yen = 0",
             "UPDATE flows SET actual_state = 'pending', actual_on = NULL, actual_yen = NULL"),
            ("""INSERT INTO balance_adjustments (account_id, on_date, observed_yen, delta_yen)
                VALUES (1, '2026-11-25', 876543, 43)""",
             "DELETE FROM balance_adjustments"),
        ]
        async with self.client() as client:
            self.assertEqual((await client.get("/daily")).status_code, 200)
            for insert, reset in violations:
                with self.subTest(statement=insert):
                    with open_database(self.db, today=TODAY) as connection:
                        connection.execute(insert)
                    response = await client.get("/daily")
                    self.assertEqual(response.status_code, 503)
                    self.assert_headers(response)
                    self.assertIn("データに異常があります。", response.text)
                    for private in (str(self.db), self.db.name, "876543", "876,543", "2026-11-25"):
                        self.assertNotIn(private, response.text)
                    with open_database(self.db, today=TODAY) as connection:
                        connection.execute(reset)
                    self.assertEqual((await client.get("/daily")).status_code, 200)

    async def test_request_guards(self):
        seed_database(self.db, today=TODAY)
        async with self.client() as client:
            for host in ("evil.invalid:8896", "localhost", "127.0.0.1:80", "LOCALHOST:8896"):
                with self.subTest(host=host):
                    response = await client.get("/daily", headers={"Host": host, "X-Forwarded-Host": "localhost:8896"})
                    self.assertEqual(response.status_code, 400)
                    self.assert_headers(response)
            response = await client.get("/daily", headers=[("Host", "localhost:8896"), ("Host", "localhost:8896")])
            self.assertEqual(response.status_code, 400)
            response = await client.get("/daily", headers={"Host": "localhost:8896", "X-Forwarded-Host": "evil.invalid"})
            self.assertEqual(response.status_code, 200)
            for method in ("POST", "PUT", "HEAD", "OPTIONS", "DELETE", "PATCH"):
                for path in ("/", "/static/planner.css"):
                    response = await client.request(method, path)
                    self.assertEqual(response.status_code, 405)
                    self.assertEqual(response.headers["allow"], "GET")
                    self.assert_headers(response)
            for query in ("month=2026-13", "month=2026-1", "month=0000-11", "month=",
                          "other=secret", "month=2026-11&month=2026-12", "month=2026-11&",
                          "month=2029-01", "month=2020-01", "account=9999", "account=1.0",
                          "account=1&account=2", "account=%31", "span=9", "span=3&span=6",
                          "days=foo", "days=all&days=moving", "span", "days="):
                response = await client.get(f"/daily?{query}")
                self.assertEqual(response.status_code, 400, query)
                self.assert_headers(response)
                self.assertNotIn(query, response.text)
            for path in ("/docs", "/redoc", "/openapi.json"):
                response = await client.get(path)
                self.assertEqual(response.status_code, 404, path)
                self.assert_headers(response)

    async def test_database_errors_and_unexpected_errors_are_sanitized(self):
        async with self.client() as client:
            response = await client.get("/daily")
            self.assertIn("データベースが見つかりません", response.text)
            self.assertFalse(self.db.exists())
            self.db.write_bytes(b"corrupt fictional data")
            corrupt = await client.get("/daily")
            self.assertIn("破損", corrupt.text)
            self.db.unlink()
            seed_database(self.db, today=TODAY)
            with closing(sqlite3.connect(self.db)) as connection, connection:
                connection.execute("PRAGMA user_version = 7777")
            version = await client.get("/daily")
            self.assertIn("データベースの版に対応していません", version.text)
            for result in (response, corrupt, version):
                self.assertEqual(result.status_code, 503)
                self.assert_headers(result)
                for text in (str(self.db), self.db.name, "7777", "corrupt fictional data"):
                    self.assertNotIn(text, result.text)
            with patch("planner.web.load_planner_data", side_effect=RuntimeError("private detail")):
                failure = await client.get("/daily")
            self.assertEqual(failure.status_code, 500)
            self.assertNotIn("private detail", failure.text)
            self.assert_headers(failure)

    async def test_expired_plan_and_database_without_fictional_marker(self):
        seed_database(self.db, today=TODAY)
        with open_database(self.db) as connection:
            connection.execute("PRAGMA application_id = 0")
        app = create_app(self.db, today=date(2029, 1, 1))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL) as client:
            response = await client.get("/daily")
            outlook = await client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("計画末を過ぎています", outlook.text)
        self.assertIn("2028年12月", response.text)
        self.assertIn("今日の月（期間外）", response.text)
        self.assertNotIn("架空データ", response.text)

    async def test_part_responses_and_full_page_links(self):
        seed_database(self.db, today=TODAY)
        cases = (
            ("/overview?account=3&span=3", "span-6", "chart", "chart", {"chart"}, "/overview",
             "みほん銀行の日末残高（2026-11-24 ～ 2027-05-24）"),
            ("/daily", "days-all", "daily", "daily", {"daily"}, "/daily", 'datetime="2026-11-01"'),
            ("/daily?days=all", "header-following", "month", "daily",
             {"daily", "monthly", "month-header", "waiting"}, "/daily", "<title>2026年12月の資金計画</title>"),
        )
        ids = {"waiting", "chart", "minimum", "daily", "monthly", "month-header"}
        async with self.client() as client:
            for initial, control, region, target, expected_ids, tab, value in cases:
                with self.subTest(region=region):
                    page = await client.get(initial)
                    snapshot = page.headers["X-Planner-Snapshot"]
                    tag = re.search(r'<(?:a|button) [^>]*id="' + control + r'"[^>]*>', page.text)[0]
                    if control == "days-all":
                        switch = page.text.split('class="segments day-switch"', 1)[1].split("</form>", 1)[0]
                        params = dict(re.findall(r'type="hidden" name="([^"]+)" value="([^"]+)"', switch))
                        destination = "/daily?" + urlencode(params | {"days": "all"})
                    else:
                        destination = unescape(re.search(r'href="([^"]+)"', tag)[1])
                    endpoint = unescape(re.search(r'hx-get="([^"]+)"', tag)[1])
                    self.assertTrue(endpoint.startswith(f"/parts/{region}?"))
                    self.assertIn(f'hx-target="#{target}"', tag)
                    sync = "chart" if region == "chart" else "planner"
                    self.assertIn(f'hx-sync="#{sync}:replace"', tag)
                    self.assertIn('hx-swap="outerHTML show:none focus-scroll:false settle:0ms"', tag)
                    response = await client.get(endpoint, headers={"HX-Request": "true", "X-Planner-Snapshot": snapshot})
                    self.assertEqual(response.status_code, 200)
                    self.assert_headers(response)
                    self.assertEqual(response.headers["X-Planner-Snapshot"], snapshot)
                    self.assertEqual(ids & set(re.findall(r'id="([^"]+)"', response.text)), expected_ids)
                    self.assertIn(value, response.text)
                    self.assertNotIn("<!doctype html>", response.text)
                    self.assertEqual(response.text.count('hx-swap-oob="true"'), 3 if region == "month" else 0)
                    self.assertEqual(parse_qs(urlsplit(response.headers["HX-Push-Url"]).query),
                                     parse_qs(urlsplit(destination).query))
                    self.assertEqual(urlsplit(destination).path, tab)
                    for url in (destination, response.headers["HX-Push-Url"]):
                        navigated = await client.get(url)
                        self.assertEqual(navigated.status_code, 200)
                        self.assertIn('aria-current="page"', navigated.text)
                        self.assertTrue(expected_ids <= set(re.findall(r'id="([^"]+)"', navigated.text)))
                    direct = await client.get(endpoint)
                    self.assertEqual(direct.status_code, 303)
                    self.assertEqual(direct.headers["Location"], response.headers["HX-Push-Url"])
                    self.assert_headers(direct)

    async def test_part_guards_and_snapshot_mismatch(self):
        seed_database(self.db, today=TODAY)
        async with self.client() as client:
            full = await client.get("/daily")
            snapshot = re.search(r'data-snapshot="([^"]+)"', full.text)[1]
            headers = {"HX-Request": "true", "X-Planner-Snapshot": snapshot}
            for method, path, extra, status in (
                ("GET", "/parts/daily", {"Host": "invalid.test"}, 400),
                ("POST", "/parts/daily", {}, 405),
                ("GET", "/parts/daily?days=foo", {}, 400),
                ("GET", "/parts/month?month=2029-01", {}, 400),
                ("GET", "/parts/chart?account=9999", {}, 400),
                ("GET", "/parts/candidates", {}, 404),
                ("GET", "/parts/chart", {"X-Planner-Snapshot": "2026-11-23:" + snapshot.split(":")[1]}, 409),
            ):
                response = await client.request(method, path, headers=headers | extra)
                self.assertEqual(response.status_code, status, path)
                self.assert_headers(response)
                self.assertNotIn("HX-Push-Url", response.headers)
            with open_database(self.db) as connection:
                connection.execute("UPDATE settings SET revision = revision + 1")
            response = await client.get("/parts/month", headers=headers)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.headers["X-Planner-Snapshot"],
                             f"2026-11-24:{int(snapshot.split(':')[1]) + 1}")
            self.assertEqual(response.text, "")
            self.assertNotIn("HX-Push-Url", response.headers)

    async def test_htmx_configuration_and_vendored_files(self):
        seed_database(self.db, today=TODAY)
        async with self.client() as client:
            full = await client.get("/daily")
            config = json.loads(re.search(r"""name="htmx-config" content='([^']+)'""", full.text)[1])
            for setting, expected in {
                "allowEval": False, "allowScriptTags": False, "includeIndicatorStyles": False,
                "selfRequestsOnly": True, "historyCacheSize": 0, "refreshOnHistoryMiss": True,
            }.items():
                self.assertIs(config[setting], expected)
            self.assertIn('hx-history="false"', full.text)
            script_path = "/static/vendor/htmx-2.0.11.min.js"
            self.assertIn(f'<script src="{script_path}" defer></script>', full.text)
            script = await client.get(script_path)
            license_response = await client.get("/static/vendor/htmx-LICENSE.txt")
            for response in (script, license_response):
                self.assertEqual(response.status_code, 200)
                self.assert_headers(response)
            self.assertEqual(
                hashlib.sha256(script.content).hexdigest(),
                "d6fdc75f204e6bdefa99b69bf1e6d4ac69b8a364f77929f45c13476b4000f717",
            )
            self.assertEqual(
                hashlib.sha256(license_response.content).hexdigest(),
                "d3d2456f76414f2456104660ebd65aff1c04cd7966b942bdabd63f3cdb316a38",
            )

    async def test_measure_10000_rows_over_three_years(self):
        quiet(self)
        seed_large_database(self.db)
        async with self.client() as client:
            for path in ("/", "/daily", "/overview", "/recurrences", "/settings",
                         "/parts/chart", "/parts/daily", "/parts/month"):
                headers = {"HX-Request": "true"} if path.startswith("/parts/") else {}
                query = "?month=2026-11&days=all" if path != "/" else "?span=all"
                if path in {"/overview", "/parts/chart"}:
                    query += "&span=all"
                timings = []
                for _ in range(3):
                    started = perf_counter()
                    response = await client.get(path + query, headers=headers)
                    timings.append(perf_counter() - started)
                    self.assertEqual(response.status_code, 200)
                    if path in {"/daily", "/parts/daily", "/parts/month"}:
                        self.assertEqual(response.text.split('id="daily-table"', 1)[1].count('<time datetime="2026-11-'), 30)
                self.assertLessEqual(max(timings), 1.0, (path, timings))
                print(f"10,000 rows / 3 years / 4 accounts, ASGI GET {path}: "
                      + ", ".join(f"{elapsed:.3f}s" for elapsed in timings))
