"""Create a deterministic, fictional planner database."""

import argparse
import sys
from contextlib import closing
from datetime import date, timedelta

from .db import (
    DatabaseError, DEFAULT_DB, _connect, _create, _database_operation,
    _database_path, _default_end_month, _SEED_ID, _validate,
)
from .loading import read_planner_data
from .recurrences import amount as monthly_amount, key_month, nominal_month, occurrences


def _populate(connection, today):
    def day(offset):
        return (today + timedelta(days=offset)).isoformat()

    start = day(-750)
    connection.executemany(
        """INSERT INTO accounts
           (id, code, name, active_from, active_to, floor_yen, planning, opening_on, opening_yen)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [
            (1, "everyday", "普通", start, None, 20_000, 1, start, 500_000),
            (2, "savings", "貯蓄", start, None, 100_000, 1, start, 2_000_000),
            (3, "sample-bank", "みほん銀行", start, None, 0, 1, day(21), 50_000),
            (4, "closed", "旧口座", start, day(-60), 0, 1, start, 35_000),
            (5, "unknown-opening", "期首未設定の口座", day(-7), None, 0, 0, None, None),
        ],
    )
    connection.executemany(
        """INSERT INTO items (id, code, name, kind, active_from, card_code, category)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        [
            (1, "salary", "架空の給与", "income", start, None, "salary"),
            (2, "bonus", "架空の賞与", "income", start, None, "bonus"),
            (3, "other", "架空の臨時収入", "income", start, None, "other"),
            (4, "card-a", "サンプルカードA", "expense", start, "card-a", "card"),
            (5, "card-b", "サンプルカードB", "expense", start, "card-b", "card"),
            (6, "rent", "架空の家賃", "expense", start, None, "other"),
            (7, "food", "架空の食費", "expense", start, None, "other"),
            (8, "travel", "架空の旅行積立", "expense", start, None, "saving"),
            (9, "utilities", "架空の光熱費", "expense", start, None, "other"),
            (10, "phone", "架空の通信費", "expense", start, None, "other"),
        ],
    )

    connection.executemany(
        """INSERT INTO recurrences
           (id, item_id, account_id, start_on, cadence, anchor_on, day_rule,
            weekend, amount_yen, payday)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [
            (1, 1, 1, start, "monthly", "2026-01-25", "anchor", "previous", 220_000, 1),
            (2, 6, 1, start, "monthly", "2026-01-31", "month_end", "next", 70_000, 0),
            (3, 2, 2, start, "yearly", "2026-12-10", "anchor", "none", 150_000, 0),
        ],
    )

    rows = []

    def flow(kind, item_id, account_id, offset, yen, *, to=None, state=None, payday=0,
             schedule_id=None, key=None, month=None):
        on = day(offset)
        if state is None:
            state = "confirmed" if offset <= 0 else "pending"
        actual_on = None if state == "pending" else on
        actual_yen = None if state == "pending" else (0 if state == "none" else yen)
        rows.append((len(rows) + 1, kind, item_id, account_id, to, on, yen,
                     state, actual_on, actual_yen, payday,
                     "recurring" if schedule_id is not None else "manual", schedule_id, key,
                     None if to else month or on[:7]))

    for period in range(-24, 12):
        offset = period * 30
        flow("expense", 4, 1, offset - 10, 60_000 if period > 0 else 80_000)
        flow("expense", 5, 1, offset - 8, 45_000)
        flow("expense", 7, 1, offset - 3, 25_000)
        if period > 0:
            flow("expense", 9, 1, offset - 6, 10_000)
            flow("expense", 10, 1, offset - 5, 5_000)
        if period % 6 == 0:
            flow("income", 3, 3, offset - 9, 12_000)

    data = read_planner_data(connection)
    for schedule_id, (rule, _) in data.recurrences.items():
        kind = data.item_metadata[rule.item_id][0]
        for key, on in occurrences(rule, data.plan_end, since=date.fromisoformat(start)):
            flow(kind, rule.item_id, rule.account_id, (on - today).days, monthly_amount(rule, nominal_month(rule, key)[1]),
                 payday=rule.payday, schedule_id=schedule_id, key=key, month=key_month(rule, key))

    flow("income", 3, 5, -6, 7_000)
    flow("expense", 8, 5, -3, 2_000)
    flow("transfer", None, 4, -60, 35_000, to=2)
    flow("transfer", None, 2, 23, 10_000, to=3)
    flow("income", 3, 3, -2, 8_000, state="pending")
    flow("expense", 8, 1, -1, 12_000, state="none")
    # Leave a single shortfall even when paydays move across weekends.
    balance = 500_000 + sum(row[6] if row[1] == "income" else -row[6]
                            for row in rows if row[3] == 1 and row[5] <= day(90) and row[7] != "none")
    flow("expense", 8, 1, 90, balance + 30_000)
    flow("income", 2, 1, 91, 300_000)
    connection.execute("INSERT INTO scenarios(id, name, position) VALUES (1, '貯蓄から普通へ5万円を移す案', 1)")
    connection.executemany(
        """INSERT INTO scenario_changes
           (id, scenario_id, position, kind, start_on, name, flow_kind, account_id, amount_yen, cadence)
           VALUES (?, 1, ?, 'add', ?, '架空の口座移動', ?, ?, 50000, 'once')""",
        [(1, 1, day(88), "expense", 2), (2, 2, day(88), "income", 1)],
    )

    # Shift an old card payment into the next month without changing its month.
    first = list(rows[0])
    first[8] = day(-699)
    rows[0] = tuple(first)
    connection.executemany(
        """INSERT INTO flows
           (id, kind, item_id, account_id, to_account_id, forecast_on, forecast_yen,
            actual_state, actual_on, actual_yen, payday, origin, schedule_id, occurrence_key, month)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        rows,
    )
    connection.executemany(
        """INSERT INTO subscriptions
           (id, name, purpose, amount_yen, renewal_anchor, cadence, usage_frequency,
            card_item_id, active_from) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [
            (1, "架空の電子書籍", "電子書籍", 1_000, day(-10), "monthly", "週に数回", 4, start),
            (2, "架空のクラウド", "ファイル保管", 5_000, day(-8), "yearly", "毎日", 5, start),
            (3, "架空まちの映像室", "動画視聴", 800, day(18), "monthly", "週末", 4, start),
        ],
    )
    connection.executemany(
        """INSERT INTO subscription_billing (subscription_id, renewal_on, flow_id, amount_yen)
           SELECT s.id, s.renewal_anchor, f.id, s.amount_yen
           FROM subscriptions AS s JOIN flows AS f
             ON f.item_id = s.card_item_id AND f.forecast_on = s.renewal_anchor
           WHERE s.id = ?""",
        [(1,), (2,)],
    )
    connection.execute(
        """INSERT INTO balance_adjustments (id, account_id, on_date, observed_yen, delta_yen)
           VALUES (1, 1, ?, 350000, 0)""",
        (day(0),),
    )
    connection.execute(
        """INSERT INTO transfer_routes
           (id, from_account_id, to_account_id, priority, lead_days, enabled)
           VALUES (1, 2, 1, 1, 2, 1)"""
    )


def seed_database(path, *, today, force=False):
    """Populate a new database or reset a database explicitly marked as fictional."""
    with _database_operation("架空データを作成できません。"):
        try:
            today - timedelta(days=750)
            end_month = _default_end_month(today)
        except (ValueError, OverflowError):
            raise DatabaseError("架空データの期間を設定できない日付です。") from None
        path = _database_path(path)
        try:
            if not path.exists():
                _create(path, today, lambda connection: _populate(connection, today))
                return
        except FileExistsError:
            pass

        if not force:
            raise DatabaseError("既存のデータベースがあります。")
        with closing(_connect(path, "rw")) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            _validate(connection)
            seed_id, = connection.execute("PRAGMA application_id").fetchone()
            if seed_id != _SEED_ID:
                raise DatabaseError("架空データの印がないため、作り直せません。")

            revision, = connection.execute("SELECT revision FROM settings WHERE id = 1").fetchone()
            if revision >= 2**63 - 1:
                raise DatabaseError("データの版を進められません。")
            connection.execute("DELETE FROM scenario_changes")
            connection.execute("DELETE FROM scenarios")
            connection.execute("DELETE FROM subscription_billing")
            connection.execute("DELETE FROM subscriptions")
            connection.execute("DELETE FROM flows")
            connection.execute("DELETE FROM balance_adjustments")
            connection.execute("DELETE FROM transfer_routes")
            connection.execute("DELETE FROM recurrences")
            connection.execute("DELETE FROM last_edit")
            connection.execute("DELETE FROM operation_receipts")
            connection.execute("DELETE FROM items")
            connection.execute("DELETE FROM accounts")
            connection.execute("DELETE FROM sqlite_sequence")
            connection.execute(
                """UPDATE settings SET plan_end_month = ?, round_unit_yen = 1000, revision = ?
                   WHERE id = 1""",
                (end_month, revision + 1),
            )
            _populate(connection, today)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(2, "引数が無効です。--db PATH と --today YYYY-MM-DD を指定してください。\n")


def main(argv=None):
    parser = _Parser(description="架空の資金計画データを作成する")
    parser.add_argument("--db", required=True, help=f"保存先（通常は {DEFAULT_DB}）")
    parser.add_argument("--today", required=True, metavar="YYYY-MM-DD")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    try:
        today = date.fromisoformat(args.today)
        if today.isoformat() != args.today:
            raise ValueError
    except ValueError:
        parser.error("invalid date")
    try:
        seed_database(args.db, today=today, force=args.force)
    except DatabaseError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
