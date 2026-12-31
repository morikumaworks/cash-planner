"""Put a checked backup back into the database in use, in one transaction."""

from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from . import Balance, backup, calculate
from .db import (
    _SCHEMA_VERSION, DatabaseError, _connect, _database_operation, _database_path, _future_actuals,
    _validate,
)
from .loading import read_planner_data
from .store import ConflictError, append_history

FAILURE = "控えに戻せませんでした。今のデータはそのままです。"


@contextmanager
def _staged(db, selected, day):
    """Yield a compared copy of the backup, already in the current version."""
    found = next(((stamp, kind, file) for stamp, kind, file in backup._generations(db)
                  if backup.generation_id(file) == selected), None)
    if found is None:
        raise DatabaseError("選んだ控えが見つかりません。設定を開き直してください。")
    stamp, kind, file = found
    with TemporaryDirectory(prefix=".planner-tmp-", dir=db.parent) as directory:
        copy = Path(directory) / "planner.db"
        backup.restore(file, copy, day=day)
        with closing(_connect(copy, "ro")) as connection:
            connection.execute("BEGIN")
            _validate(connection)
            if _future_actuals(connection, day):
                raise DatabaseError("今日より後の実績がある控えのため、戻せません。")
            yield connection, copy, stamp, kind


def _facts(connection, day):
    data = read_planner_data(connection)
    balances = {}
    total = Balance("outside")
    if day <= data.plan_end:
        plan = calculate(data.accounts, data.flows, data.adjustments, today=day, display_start=day, plan_end=day)
        balances = {data.account_names[account.id]: plan.cells[day][account.id].balance for account in data.accounts}
        total = plan.living_funds[day]
    changed = connection.execute("SELECT saved_at FROM edit_history ORDER BY id DESC LIMIT 1").fetchone()
    return dict(flows=len(data.flows), accounts=len(data.accounts), balances=balances, total=total,
                changed=changed[0][:19].replace("T", " ") if changed else "記録なし")


def preview(path, selected, *, day):
    """Return what is in the database now and what the backup would bring back."""
    with _database_operation(FAILURE):
        db = _database_path(path)
        with _staged(db, selected, day) as (chosen, _, stamp, kind):
            with closing(_connect(db, "ro")) as connection:
                connection.execute("BEGIN")
                _validate(connection)
                return dict(now=_facts(connection, day), then=_facts(chosen, day), stamp=stamp, kind=kind)


def _replace_rows(connection):
    """Copy every table of the attached backup. The caller owns the transaction."""
    triggers = connection.execute("SELECT name, sql FROM main.sqlite_schema WHERE type = 'trigger'").fetchall()
    for name, _ in triggers:  # The history cannot be replaced while its own guards are in place.
        connection.execute(f'DROP TRIGGER main."{name}"')
    for table in sorted(backup._tables(connection), key=lambda name: name == "sqlite_sequence"):
        connection.execute(f'DELETE FROM main."{table}"')
        connection.execute(f'INSERT INTO main."{table}" SELECT * FROM chosen."{table}"')
    for _, sql in triggers:
        connection.execute(sql)
    application_id, = connection.execute("PRAGMA chosen.application_id").fetchone()
    connection.execute(f"PRAGMA main.application_id = {application_id}")


def restore_current(path, selected, *, day, expected_revision):
    """Replace the current data with a backup, or leave it untouched on any failure."""
    with _database_operation(FAILURE):
        db = _database_path(path)
        with _staged(db, selected, day) as (chosen, copy, stamp, kind):
            with closing(_connect(db, "rw")) as connection:
                # Rows are replaced table by table; _validate checks the references before the commit.
                connection.execute("PRAGMA foreign_keys = OFF")
                connection.execute("ATTACH DATABASE ? AS chosen", (f"{copy.as_uri()}?mode=ro",))
                with connection:
                    connection.execute("BEGIN IMMEDIATE")
                    _validate(connection)
                    revision, = connection.execute("SELECT revision FROM main.settings").fetchone()
                    if revision != expected_revision:
                        raise ConflictError()
                    # The write lock keeps this backup equal to the data that is about to be replaced.
                    safety = backup.create(db, kind="restore", day=day, expected_version=_SCHEMA_VERSION)
                    used, = connection.execute("SELECT coalesce(max(id), 0) FROM main.edit_history").fetchone()
                    _replace_rows(connection)
                    if backup._compare(chosen, connection, _SCHEMA_VERSION, _SCHEMA_VERSION, day)[1]:
                        raise DatabaseError("戻した内容が控えと一致しません。今のデータはそのままです。")
                    restored, = connection.execute("SELECT revision FROM main.settings").fetchone()
                    revision = max(revision, restored) + 1
                    # A page opened before the restore must never match the restored data.
                    connection.execute("UPDATE main.settings SET revision = ?", (revision,))
                    connection.execute("DELETE FROM main.last_edit")
                    # The versions of scenarios follow the history, so both go on above every number used before.
                    top, = connection.execute("SELECT coalesce(max(id), 0) FROM main.edit_history").fetchone()
                    entry = max(used, top) + 1
                    append_history(connection, "restore", day, revision,
                                   {"source": f"{stamp:%Y-%m-%d %H:%M:%S}（{backup.KINDS[kind]}）"}, id_=entry)
                    connection.execute("UPDATE main.scenarios SET version = ?", (entry,))
                    _validate(connection)
            return safety.warnings
