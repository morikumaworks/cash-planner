"""SQLite initialization and connections for the planner."""

import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from .compat import TOKYO, WINDOWS




def data_directory():
    """The one folder that holds the database, backups and exports."""
    if WINDOWS:
        root = os.environ.get("LOCALAPPDATA")
        return Path(root) / "CashPlanner" if root else Path("~/AppData/Local/CashPlanner")
    return Path("~/.local/share/cash-planner")


DEFAULT_DB = data_directory() / "planner.db"
_SCHEMAS = (
    Path(__file__).with_name("schema") / "001_initial.sql",
    Path(__file__).with_name("schema") / "002_stage2.sql",
    Path(__file__).with_name("schema") / "003_stage3.sql",
    Path(__file__).with_name("schema") / "004_reserved.sql",
    Path(__file__).with_name("schema") / "005_item_category.sql",
    Path(__file__).with_name("schema") / "006_edit_history.sql",
    Path(__file__).with_name("schema") / "007_scenario.sql",
    Path(__file__).with_name("schema") / "008_recurrence_months.sql",
    Path(__file__).with_name("schema") / "009_flow_month.sql",
)
_REPOSITORY = Path(__file__).resolve().parent.parent
_SCHEMA_VERSION = 9
_SEED_ID = 0x48423253


class DatabaseError(RuntimeError):
    """An error safe to display without including storage paths or values."""


@contextmanager
def _database_operation(message):
    try:
        yield
    except DatabaseError:
        raise
    except sqlite3.DatabaseError as error:
        primary_code = getattr(error, "sqlite_errorcode", 0) & 0xFF
        if primary_code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            raise DatabaseError("SQLiteデータベースとして読み取れないか、破損しています。") from None
        raise DatabaseError(message) from None
    except (OSError, sqlite3.Error, ValueError, RuntimeError):
        raise DatabaseError(message) from None


def _database_path(path):
    path = Path(path).expanduser().absolute()
    resolved = path.resolve()
    if path.is_relative_to(_REPOSITORY) or resolved.is_relative_to(_REPOSITORY):
        raise DatabaseError("保存先にはリポジトリ外の場所を指定してください。")
    return resolved


def _connect(path, mode):
    connection = sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA trusted_schema = OFF")
    except sqlite3.Error:
        connection.close()
        raise
    return connection


def _schema_objects(connection):
    return connection.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY type, name"
    ).fetchall()


def business_day():
    return datetime.now(TOKYO).date()


def _version(connection):
    return connection.execute("PRAGMA user_version").fetchone()[0]


def _run_schema(connection, version):
    # executescript commits an open transaction before running SQL.
    statement = ""
    for line in _SCHEMAS[version - 1].read_text(encoding="utf-8").splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            connection.execute(statement)
            statement = ""
    if statement.strip():
        raise DatabaseError("スキーマの定義が不完全です。")


def _validate(connection, *, version=_SCHEMA_VERSION):
    actual_version = _version(connection)
    if actual_version != version:
        raise DatabaseError("データベースの版に対応していません。")
    with closing(sqlite3.connect(":memory:")) as reference:
        for number in range(1, version + 1):
            _run_schema(reference, number)
        matches_schema = _schema_objects(connection) == _schema_objects(reference)
    if (
        not matches_schema
        or connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
        or connection.execute("SELECT 1 FROM settings WHERE id = 1").fetchone() is None
    ):
        raise DatabaseError("データベースの構造または整合性に異常があります。")
    if version >= 5 and connection.execute(
        "SELECT 1 FROM items WHERE (category = 'card') <> (card_code IS NOT NULL)"
    ).fetchone():
        raise DatabaseError("カードの種類が一致しません。")
    if version >= 9 and _invalid_month(connection):
        raise DatabaseError("予定・実績の月が一致しません。")
    if version >= 8:
        from .recurrences import read_months
        try:
            for months, cadence in connection.execute("SELECT months, cadence FROM recurrences WHERE months <> ''"):
                read_months(months, cadence)
        except ValueError:
            raise DatabaseError("このアプリより新しい版で決めた、月ごとの金額があります。新しい版のアプリで開いてください。") from None
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise DatabaseError("データベースの構造または整合性に異常があります。")
    if _outside_active_period(connection):
        raise DatabaseError("口座または項目の有効期間外の記録があります。")
    if version >= 2 and _invalid_recurrence(connection):
        raise DatabaseError("定期登録の状態に異常があります。")

    if version >= 3 and _invalid_subscription(connection):
        raise DatabaseError("サブスクのカードまたは内訳の状態に異常があります。")


def _invalid_subscription(connection):
    return connection.execute(
        """SELECT 1 FROM subscriptions AS s JOIN items AS card ON card.id = s.card_item_id
           WHERE nullif(card.card_code, '') IS NULL
           UNION ALL
           SELECT 1 FROM subscription_billing AS b
           JOIN subscriptions AS s ON s.id = b.subscription_id
           JOIN items AS card ON card.id = s.card_item_id
           JOIN flows AS f ON f.id = b.flow_id
           LEFT JOIN items AS item ON item.id = f.item_id
           WHERE item.card_code IS NULL OR item.card_code <> card.card_code
              OR f.visibility <> 'visible'
              OR b.renewal_on < s.active_from OR b.renewal_on > s.active_to
              OR (s.cadence = 'yearly' AND substr(b.renewal_on, 6, 2) <> substr(s.renewal_anchor, 6, 2))
              OR CAST(substr(b.renewal_on, 9, 2) AS INTEGER) <> min(
                     CAST(substr(s.renewal_anchor, 9, 2) AS INTEGER),
                     coalesce(CAST(strftime('%d', substr(b.renewal_on, 1, 7) || '-01',
                                            '+1 month', '-1 day') AS INTEGER), 31))
           LIMIT 1"""
    ).fetchone() is not None


def _outside_active_period(connection):
    return connection.execute(
        """WITH flow_days AS (
               SELECT account_id, to_account_id, item_id, forecast_on AS day FROM flows
               UNION ALL
               SELECT account_id, to_account_id, item_id, actual_on FROM flows
               WHERE actual_on IS NOT NULL
           )
           SELECT 1 FROM flow_days AS f
           JOIN accounts AS a ON a.id = f.account_id OR a.id = f.to_account_id
           LEFT JOIN items AS i ON i.id = f.item_id
           WHERE f.day < a.active_from OR f.day > a.active_to
              OR f.day < i.active_from OR f.day > i.active_to
           UNION ALL
           SELECT 1 FROM balance_adjustments AS b JOIN accounts AS a ON a.id = b.account_id
           WHERE b.on_date < a.active_from OR b.on_date > a.active_to
           LIMIT 1"""
    ).fetchone() is not None


def _invalid_month(connection):
    return connection.execute(
        """SELECT 1 FROM flows f LEFT JOIN recurrences r ON r.id = f.schedule_id
           WHERE (f.kind = 'transfer') <> (f.month IS NULL)
              OR (r.cadence = 'monthly' AND f.month <> f.occurrence_key)
              OR (r.cadence = 'yearly' AND substr(f.month, 1, 4) <> f.occurrence_key) LIMIT 1"""
    ).fetchone() is not None


def _invalid_recurrence(connection):
    return connection.execute(
        """SELECT 1 FROM recurrences AS r JOIN items AS i ON i.id = r.item_id
           WHERE r.payday = 1 AND i.kind <> 'income'
           UNION ALL
           SELECT 1 FROM flows AS f JOIN recurrences AS r ON r.id = f.schedule_id
           WHERE length(f.occurrence_key) <> CASE r.cadence WHEN 'monthly' THEN 7 ELSE 4 END
           LIMIT 1"""
    ).fetchone() is not None


def _future_actuals(connection, today):
    day = today.isoformat()
    return connection.execute(
        """SELECT 1 FROM flows WHERE actual_on > ?
           UNION ALL
           SELECT 1 FROM balance_adjustments WHERE on_date > ?
           LIMIT 1""",
        (day, day),
    ).fetchone() is not None


def _make_parents(directory):
    if not directory.is_dir():
        _make_parents(directory.parent)
        directory.mkdir(mode=0o700, exist_ok=True)


def _default_end_month(today):
    return today.replace(year=today.year + 2, month=12, day=1).isoformat()[:7]


def _create(path, today, populate=None):
    _make_parents(path.parent)
    # A completed database becomes visible in one step without replacing any existing file.
    with TemporaryDirectory(dir=path.parent) as directory:
        temporary = Path(directory) / "planner.db"
        temporary.touch(mode=0o600)
        with closing(_connect(temporary, "rw")) as connection:
            connection.execute("BEGIN")
            for version in range(1, _SCHEMA_VERSION + 1):
                _run_schema(connection, version)
            connection.execute(
                "INSERT INTO settings (id, plan_end_month) VALUES (1, ?)",
                (_default_end_month(today),),
            )
            if populate is not None:
                populate(connection)
                connection.execute(f"PRAGMA application_id = {_SEED_ID}")
            connection.commit()
        os.link(temporary, path)


@contextmanager
def open_database(path=DEFAULT_DB, *, today=None):
    """Initialize a missing database, then yield a validated write transaction."""
    with _database_operation("データベースを初期化または開くことができません。"):
        path = _database_path(path)
        if not path.exists():
            if today is None:
                today = business_day()
            try:
                _create(path, today)
            except FileExistsError:
                # Another initializer published the database first.
                pass
        with closing(_connect(path, "rw")) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            _validate(connection)
            yield connection


@contextmanager
def open_readonly(path=DEFAULT_DB, *, today=None):
    """Yield a consistent read-only snapshot without creating a database."""
    with _database_operation("データベースを読み取ることができません。"):
        path = _database_path(path)
        if not path.exists():
            raise DatabaseError("データベースが見つかりません。")
        with closing(_connect(path, "ro")) as connection:
            connection.execute("BEGIN")
            _validate(connection)
            if _future_actuals(connection, business_day() if today is None else today):
                raise DatabaseError("データに異常があります。")
            yield connection
