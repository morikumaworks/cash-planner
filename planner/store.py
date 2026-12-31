"""Atomic, versioned changes for planner operation handlers."""

import hashlib
import json
import sqlite3
import unicodedata
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from .compat import TOKYO

from .db import (
    DatabaseError, DEFAULT_DB, _connect, _database_operation, _database_path, _future_actuals,
    _invalid_month, _invalid_recurrence, _invalid_subscription, _outside_active_period, _validate, business_day,
)
from .loading import PlannerData, read_planner_data
from .reconciliation import reversal_differences


class StoreError(Exception):
    """A save error whose message is safe to display."""


class InputError(StoreError):
    def __init__(self):
        super().__init__("入力が無効です。")


class PeriodError(StoreError):
    def __init__(self):
        super().__init__("許可された日付または有効期間の範囲外です。")


class ConflictError(StoreError):
    def __init__(self, message="保存の前提または受付キーが競合しています。"):
        super().__init__(message)


class NotFoundError(StoreError):
    def __init__(self):
        super().__init__("対象が見つかりません。")


class NotAllowedError(StoreError):
    def __init__(self):
        super().__init__("対象の変更は許可されていません。")


_TABLES = frozenset({
    "accounts", "items", "flows", "balance_adjustments", "transfer_routes", "recurrences", "settings",
    "subscriptions", "subscription_billing",
})
_UNDO_OPERATIONS = frozenset({
    "transfer-confirm", "transfer-settings",
    "row-plan", "row-actual", "row-as_planned", "row-none", "row-clear",
    "row-exclude", "row-restore", "row-bulk", "row-item", "row-payday",
    "master-account", "master-item", "master-order",
    "subscription-new", "subscription-edit", "subscription-end", "subscription-billing",
    "recurrence-new", "recurrence-revise", "recurrence-end", "recurrence-past", "recurrence-horizon",
    "balance-adjust", "balance-ack", "balance-cancel_adjustment", "balance-opening",
})
_DATE_COLUMNS = frozenset({
    "active_from", "active_to", "opening_on", "forecast_on", "actual_on",
    "on_date", "start_on", "end_on", "anchor_on", "renewal_on", "renewal_anchor",
})


@dataclass(frozen=True)
class Change:
    table: str
    values: dict | None  # None deletes an existing row.
    row_id: int | None = None  # Omit the ID to insert.
    version: int | None = None


@dataclass(frozen=True)
class SaveResult:
    revision: int
    business_day: date
    rows: tuple[tuple[str, int], ...]


def name_key(name):
    """What a person sees of a name: the same for full-width letters and invisible characters."""
    text = unicodedata.normalize("NFKC", name)
    return " ".join("".join(char for char in text if unicodedata.category(char) != "Cf"
                            and not "\ufe00" <= char <= "\ufe0f" and not "\U000e0100" <= char <= "\U000e01ef").split())


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _data_digest(connection, operation, history, *, tables=_TABLES):
    # Direct SQL writers may change data without incrementing either version.
    application_id, = connection.execute("PRAGMA application_id").fetchone()
    digest = hashlib.sha256(_json([application_id, operation, history]).encode())
    for table in sorted(tables):
        for row in connection.execute(f"SELECT * FROM {table} ORDER BY id"):
            digest.update(_json([table, *row]).encode() + b"\n")
    sequence = connection.execute("SELECT name, seq FROM sqlite_sequence ORDER BY name")
    digest.update(_json(list(map(tuple, sequence))).encode())
    return digest.hexdigest()


def _integer(value):
    return type(value) is int and -(2**63) <= value < 2**63


def _text(value):
    if type(value) is not str:
        return False
    try:
        value.encode("utf-8")
    except UnicodeError:
        return False
    return "\x00" not in value


def _prepare(connection, changes):
    if type(changes) not in (tuple, list) or not changes:
        raise InputError()
    prepared = []
    targets = set()
    columns_by_table = {}
    for change in changes:
        if type(change) is not Change:
            raise InputError()
        table, values, row_id, version = change.table, change.values, change.row_id, change.version
        if type(table) is not str or table not in _TABLES:
            raise NotAllowedError()
        if table == "settings" and (row_id != 1 or type(values) is not dict
                                    or values.keys() not in ({"plan_end_month"}, {"round_unit_yen"})):
            raise NotAllowedError()
        if row_id is None:
            if version is not None or values is None:
                raise InputError()
        else:
            if not _integer(row_id) or not _integer(version):
                raise InputError()
            if (table, row_id) in targets:
                raise InputError()
            targets.add((table, row_id))
        if values is None:
            prepared.append((table, row_id, version, None))
            continue
        if type(values) is not dict or not values:
            raise InputError()
        if table not in columns_by_table:
            columns_by_table[table] = {
                name: (kind, required)
                for _, name, kind, required, _, _ in connection.execute(f"PRAGMA table_info({table})")
            }
        columns = columns_by_table[table]
        encoded = {}
        for name, value in values.items():
            if type(name) is not str or name not in columns or name in ("id", "version"):
                raise NotAllowedError()
            kind, required = columns[name]
            if value is None and not required:
                encoded[name] = None
            elif name in _DATE_COLUMNS and type(value) is date:
                encoded[name] = value.isoformat()
            elif name not in _DATE_COLUMNS and (
                (kind == "INTEGER" and _integer(value)) or (kind == "TEXT" and _text(value))
            ):
                encoded[name] = value
            else:
                raise InputError()
        prepared.append((table, row_id, version, encoded))
    return prepared


def _before_rows(connection, prepared):
    rows = []
    for table, row_id, version, _ in prepared:
        old = None
        if row_id is not None:
            old = connection.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,)).fetchone()
            if old is None:
                raise NotFoundError()
            if old["revision" if table == "settings" else "version"] != version:
                raise ConflictError()
        rows.append(old)
    return rows


def _apply(connection, prepared):
    before = []
    rows = []
    new_schedule = None
    for (table, row_id, _, values), old in zip(prepared, _before_rows(connection, prepared)):
        if table == "flows" and values is not None and (old is None or values.get("kind", old["kind"]) != old["kind"]):
            if (values.get("kind") == "transfer") != (values.get("month") is None):
                raise InputError()
        if row_id is None:
            if table == "flows" and values.get("origin") == "recurring" and "schedule_id" not in values:
                if new_schedule is None:
                    raise InputError()
                # The new schedule and its occurrences share the same transaction.
                values = dict(values, schedule_id=new_schedule)
            columns = ", ".join(values)
            parameters = ", ".join("?" for _ in values)
            cursor = connection.execute(
                f"INSERT INTO {table} ({columns}) VALUES ({parameters})", tuple(values.values())
            )
            row_id = cursor.lastrowid
            if table == "recurrences":
                new_schedule = row_id
        elif values is None:
            connection.execute(f"DELETE FROM {table} WHERE id = ?", (row_id,))
        else:
            origin = values.get("origin", old["origin"]) if table == "flows" else None
            if table == "flows" and values.get("origin") == "recurring" and old["origin"] in ("manual", "recurring"):
                if "schedule_id" not in values:
                    if new_schedule is None:
                        raise InputError()
                    values = dict(values, schedule_id=new_schedule)
            elif table == "flows" and origin != old["origin"]:
                if not (old["origin"] == "recurring" and origin == "manual"):
                    raise NotAllowedError()
            assignments = ", ".join(f"{name} = ?" for name in values)
            version_update = "" if table == "settings" else ", version = version + 1"
            connection.execute(
                f"UPDATE {table} SET {assignments}{version_update} WHERE id = ?",
                (*values.values(), row_id),
            )
        before.append({"table": table, "id": row_id, "before": dict(old) if old is not None else None})
        rows.append((table, row_id))
    return before, tuple(rows)


def _receipt_result(receipt):
    try:
        day, rows = json.loads(receipt["result_ref"])
        if type(rows) is not list or not rows:
            raise ValueError
        for table, row_id in rows:
            if type(table) is not str or table not in _TABLES or not _integer(row_id):
                raise ValueError
        return SaveResult(receipt["committed_revision"], date.fromisoformat(day),
                          tuple(map(tuple, rows)))
    except (ValueError, TypeError):
        raise DatabaseError("保存の受付記録に異常があります。") from None


def save_operation(operation, changes, *, path=DEFAULT_DB, request_key=None, today=None,
                   expected_day=None, expected_revision=None, request_payload=None,
                   with_connection=False, before_write=None, check=None, note=None):
    """Save one operation on an existing DB and return its original result on replay.

    Trusted handlers authorize the operation and supply typed changes. Optional
    day and revision preconditions bind the save to a previous confirmation.
    A trusted handler may defer building changes until after replay and snapshot
    checks by passing a callable and its canonical, JSON-serializable request.
    With with_connection=True the callable receives the active write connection.
    The optional before_write callback receives the transaction business day.
    The optional check receives the connection before the rows are written and returns what is called after:
    raising a StoreError there leaves nothing written. The note is kept with the history of the operation.
    """
    if not _text(operation) or not operation or (
        request_key is not None and (not _text(request_key) or not request_key)
    ):
        raise InputError()
    if (today is not None and type(today) is not date) or (
        expected_day is not None and type(expected_day) is not date
    ):
        raise InputError()
    if expected_revision is not None and (
        not _integer(expected_revision) or expected_revision < 0
    ):
        raise InputError()

    with _database_operation("操作を保存できません。"):
        path = _database_path(path)
        with closing(_connect(path, "rw")) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if today is None:
                today = business_day()
            _validate(connection)
            connection.row_factory = sqlite3.Row
            deferred = callable(changes)
            if deferred and (request_key is None or request_payload is None
                             or expected_day is None or expected_revision is None):
                raise InputError()
            prepared = None if deferred else _prepare(connection, changes)
            if request_key is not None:
                payload = _json([
                    ["request", request_payload] if deferred else prepared,
                    expected_day.isoformat() if expected_day else None, expected_revision,
                ])
                digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
                receipt = connection.execute(
                    """SELECT operation, payload_digest, result_ref, committed_revision
                       FROM operation_receipts WHERE request_key = ?""",
                    (request_key,),
                ).fetchone()
                if receipt is not None:
                    if (receipt["operation"], receipt["payload_digest"]) != (operation, digest):
                        raise ConflictError()
                    return _receipt_result(receipt)

            revision, = connection.execute("SELECT revision FROM settings WHERE id = 1").fetchone()
            if (expected_day is not None and expected_day != today) or (
                expected_revision is not None and expected_revision != revision
            ):
                raise ConflictError()
            if deferred:
                prepared = _prepare(connection, changes(connection) if with_connection else changes())
            if before_write is not None:
                before_write(today)
            written = check(connection) if check is not None else None
            try:
                before, rows = _apply(connection, prepared)
                if _outside_active_period(connection) or _future_actuals(connection, today):
                    raise PeriodError()
                if _invalid_month(connection) or _invalid_recurrence(connection):
                    raise InputError()

                if _invalid_subscription(connection):
                    raise StoreError("サブスクが参照するカード・引落行・更新日の対応を先に見直してください。")

                revision += 1
                if not _integer(revision):
                    raise ConflictError()
                connection.execute("UPDATE settings SET revision = ? WHERE id = 1", (revision,))
                _record_rows(connection, operation, today, revision, before, note)
                if written is not None:
                    written()
                history = {"business_day": today.isoformat(), "rows": before}
                if operation in _UNDO_OPERATIONS:
                    history["saved_at"] = datetime.now(TOKYO).isoformat(timespec="seconds")
                    history["after_digest"] = _data_digest(connection, operation, history)
                connection.execute(
                    """INSERT INTO last_edit (id, operation, after_revision, before_payload)
                       VALUES (1, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET
                       operation = excluded.operation, after_revision = excluded.after_revision,
                       before_payload = excluded.before_payload""",
                    (operation, revision, _json(history)),
                )
                if request_key is not None:
                    connection.execute(
                        """INSERT INTO operation_receipts
                           (request_key, operation, payload_digest, result_ref, committed_revision)
                           VALUES (?, ?, ?, ?, ?)""",
                        (request_key, operation, digest, _json([today.isoformat(), rows]), revision),
                    )
            except sqlite3.IntegrityError as error:
                if error.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                    raise ConflictError() from None
                raise InputError() from None
            return SaveResult(revision, today, rows)


class UndoUnavailable(StoreError):
    """The latest operation cannot be reversed."""


class NoUndo(UndoUnavailable):
    """There is no latest ordinary edit to show."""


@dataclass(frozen=True)
class UndoPreview:
    operation: str
    revision: int
    business_day: date
    saved_at: datetime
    rows: tuple[tuple[str, int, dict | None, dict | None], ...]
    reconciliation: tuple
    current_data: PlannerData


def _undo_history(connection, revision):
    record = connection.execute(
        "SELECT operation, after_revision, before_payload FROM last_edit WHERE id = 1"
    ).fetchone()
    if record is None:
        raise NoUndo("取り消せる操作がありません。既に取り消された可能性があります。")
    operation, after_revision, payload = record
    if revision != after_revision:
        raise ConflictError("保存後にデータの版が変わったため、取り消せません。")
    if not _integer(revision + 1):
        raise UndoUnavailable("データの版を進められないため、取り消せません。")
    if operation not in _UNDO_OPERATIONS:
        raise NoUndo("直前の操作はこの画面から取り消せません。")
    try:
        history = json.loads(payload)
        if "after_digest" not in history:
            raise UndoUnavailable("この操作は取消導入前に保存されたため、取り消せません。")
        if history.pop("after_digest") != _data_digest(connection, operation, history):
            raise ConflictError("保存後にデータや参照先が外部で変わったため、取り消せません。")
        rows = history["rows"]
        if not rows:
            raise ValueError
        return operation, date.fromisoformat(history["business_day"]), datetime.fromisoformat(
            history["saved_at"]), rows
    except (KeyError, ValueError, TypeError):
        raise UndoUnavailable("直前の操作の記録を確認できないため、取り消せません。") from None


def _reverse(connection, rows, today):
    changes = []
    # Reverse the original write order so dependent rows are removed first.
    for entry in reversed(rows):
        table, row_id, before = entry["table"], entry["id"], entry["before"]
        if table not in _TABLES or not _integer(row_id):
            raise UndoUnavailable("取消対象の記録が無効です。")
        cursor = connection.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,))
        columns = tuple(field[0] for field in cursor.description)
        row = cursor.fetchone()
        current = dict(zip(columns, row)) if row is not None else None
        if table == "settings":
            if (row_id != 1 or current is None or before is None or before.keys() != set(columns)
                    or before["id"] != row_id or current["revision"] != before["revision"] + 1):
                raise UndoUnavailable("取消対象の計画設定の記録が無効です。")
            connection.execute("UPDATE settings SET plan_end_month = ?, round_unit_yen = ? WHERE id = 1",
                               (before["plan_end_month"], before["round_unit_yen"]))
        elif before is None:
            if current is None or current["version"] != 1:
                raise ConflictError("取消対象の行が変わっています。")
            reference = {"accounts": "account_id", "items": "item_id", "flows": "flow_id"}.get(table)
            used = reference and connection.execute(
                f"""SELECT name FROM scenarios WHERE id IN
                    (SELECT scenario_id FROM scenario_changes WHERE {reference} = ?) ORDER BY position""",
                (row_id,)).fetchone()
            if used:
                raise UndoUnavailable(f"追加した内容を試算「{used[0]}」が使っているため、取り消せません。"
                                      "先に、その試算から条件を外してください。")
            connection.execute(f"DELETE FROM {table} WHERE id = ?", (row_id,))
        else:
            if before.keys() != set(columns) or before["id"] != row_id:
                raise UndoUnavailable("取消対象の記録が無効です。")
            version = before["version"] + (1 if current is None else 2)
            if not _integer(version) or (current is not None and current["version"] != version - 1):
                raise ConflictError("取消対象の行の版が変わっています。")
            if current is None:
                parameters = ", ".join("?" for _ in columns)
                connection.execute(
                    f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({parameters})",
                    tuple(version if column == "version" else before[column] for column in columns),
                )
            else:
                fields = [column for column in columns if column not in {"id", "version"}]
                assignments = ", ".join(f"{column} = ?" for column in fields)
                connection.execute(f"UPDATE {table} SET {assignments}, version = ? WHERE id = ?",
                                   (*(before[column] for column in fields), version, row_id))
        changes.append((table, row_id, current, before))

    if _future_actuals(connection, today):
        raise UndoUnavailable("取消後の実績日または観測日が現在の業務日より後になるため、取り消せません。")
    if _outside_active_period(connection):
        raise UndoUnavailable("取消後に口座または項目の有効期間外になるため、取り消せません。")
    if (_invalid_month(connection) or _invalid_recurrence(connection) or _invalid_subscription(connection)
            or connection.execute("PRAGMA foreign_key_check").fetchone()):
        raise UndoUnavailable("取消後に参照先または状態が無効になるため、取り消せません。")
    return tuple(reversed(changes))


def _reverse_checked(connection, rows, today):
    try:
        return _reverse(connection, rows, today)
    except sqlite3.IntegrityError:
        raise UndoUnavailable("取消後に参照先または状態が無効になるため、取り消せません。") from None


def latest_undo(path=DEFAULT_DB, *, expected_revision):
    """Read the latest operation and its before-images without simulating reversal."""
    with _database_operation("取消の記録を確認できません。"):
        with closing(_connect(_database_path(path), "ro")) as connection:
            connection.execute("BEGIN")
            revision, = connection.execute("SELECT revision FROM settings WHERE id = 1").fetchone()
            if revision != expected_revision:
                raise ConflictError("データの版が変わりました。一覧を再表示してください。")
            operation, _, saved_at, rows = _undo_history(connection, revision)
            return operation, saved_at, rows


def preview_undo(path=DEFAULT_DB, *, today, expected_revision):
    """Try the reversal in memory using a read-only, consistent database snapshot."""
    with _database_operation("取消を確認できません。"):
        with closing(_connect(_database_path(path), "ro")) as source:
            source.execute("BEGIN")
            revision, = source.execute("SELECT revision FROM settings WHERE id = 1").fetchone()
            if revision != expected_revision:
                raise ConflictError("データの版が変わりました。一覧を再表示してください。")
            operation, day, saved_at, rows = _undo_history(source, revision)
            with closing(sqlite3.connect(":memory:")) as copy:
                source.backup(copy)
                copy.execute("PRAGMA foreign_keys = ON")
                copy.execute("PRAGMA trusted_schema = OFF")
                _validate(copy)
                return _review_reversal(copy, operation, revision, day, saved_at, rows, today)


def _review_reversal(connection, operation, revision, day, saved_at, rows, today):
    current = read_planner_data(connection)
    try:
        changes = _reverse_checked(connection, rows, today)
        try:
            reconciliation = reversal_differences(current, read_planner_data(connection), today)
        except OverflowError:
            raise UndoUnavailable("取消後の残高・合計が計算範囲を超えます。") from None
    except UndoUnavailable as error:
        if day != today:
            raise UndoUnavailable(f"保存時の業務日 {day} → 現在の業務日 {today}。{error}") from None
        raise
    return UndoPreview(operation, revision, day, saved_at, changes, reconciliation, current)


def undo_operation(*, path=DEFAULT_DB, request_key, expected_day, expected_revision, today=None,
                   before_write=None):
    """Consume the latest edit atomically, preserving the original save receipt."""
    if (not _text(request_key) or not request_key or type(expected_day) is not date
        or not _integer(expected_revision) or expected_revision < 0
        or (today is not None and type(today) is not date)):
        raise InputError()
    digest = hashlib.sha256(_json([expected_day.isoformat(), expected_revision]).encode()).hexdigest()
    with _database_operation("取消を保存できません。"):
        with closing(_connect(_database_path(path), "rw")) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if today is None:
                today = business_day()
            _validate(connection)
            cursor = connection.cursor()
            cursor.row_factory = sqlite3.Row
            receipt = cursor.execute(
                """SELECT operation, payload_digest, result_ref, committed_revision
                   FROM operation_receipts WHERE request_key = ?""", (request_key,),
            ).fetchone()
            if receipt is not None:
                if (receipt["operation"], receipt["payload_digest"]) != ("undo", digest):
                    raise ConflictError()
                return _receipt_result(receipt)

            revision, = connection.execute("SELECT revision FROM settings WHERE id = 1").fetchone()
            if expected_day != today:
                raise ConflictError(
                    f"業務日が変わりました（{expected_day} → {today}）。取消内容を確認し直してください。"
                )
            if expected_revision != revision:
                raise ConflictError("確認後にデータの版が変わりました。一覧を再表示してください。")
            operation, day, saved_at, rows = _undo_history(connection, revision)
            if before_write is not None:
                before_write(today)
            preview = _review_reversal(connection, operation, revision, day, saved_at, rows, today)
            targets = tuple((table, row_id) for table, row_id, _, _ in preview.rows)
            connection.execute("UPDATE settings SET revision = ? WHERE id = 1", (revision + 1,))
            _record_rows(connection, "undo", today, revision + 1, [
                {"table": table, "id": key, "before": current}
                for table, key, current, _ in preview.rows
            ])
            connection.execute("DELETE FROM last_edit WHERE id = 1")
            connection.execute(
                """INSERT INTO operation_receipts
                   (request_key, operation, payload_digest, result_ref, committed_revision)
                   VALUES (?, 'undo', ?, ?, ?)""",
                (request_key, digest, _json([today.isoformat(), targets]), revision + 1),
            )
            return SaveResult(revision + 1, today, targets)


def append_history(connection, operation, today, revision, payload, *, id_=None):
    connection.execute(
        """INSERT INTO edit_history (id, saved_at, operation, business_day, revision, payload)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (id_, datetime.now(TOKYO).isoformat(timespec="seconds"), operation,
         today.isoformat(), revision, _json(payload)),
    )


def _record_rows(connection, operation, today, revision, before, note=None):
    cursor = connection.cursor()
    cursor.row_factory = sqlite3.Row
    rows = []
    # Keep names even if a later undo removes the referenced master.
    names = {"accounts": {}, "items": {}, "subscriptions": {}, "flows": {}}
    references = {"flow_id": "flows", "account_id": "accounts", "from_account_id": "accounts",
                  "to_account_id": "accounts", "item_id": "items",
                  "card_item_id": "items", "subscription_id": "subscriptions"}
    for entry in before:
        table, key = entry["table"], entry["id"]
        row = cursor.execute(f"SELECT * FROM {table} WHERE id = ?", (key,)).fetchone()
        after = dict(row) if row is not None else None
        rows.append(dict(entry, after=after))
        if table in names and table != "flows":
            names[table][str(key)] = (after or entry["before"])["name"]
        for values in (entry["before"], after):
            if values:
                for field, target in references.items():
                    if values.get(field) is not None:
                        names[target].setdefault(str(values[field]), None)
    for table, mapping in names.items():
        for key, name in mapping.items():
            if name is None:
                column = "coalesce(actual_on, forecast_on)" if table == "flows" else "name"
                row = cursor.execute(f"SELECT {column} FROM {table} WHERE id = ?", (key,)).fetchone()
                if row:
                    mapping[key] = row[0]
    append_history(connection, operation, today, revision,
                   {"rows": rows, "names": names} | ({"note": note} if note else {}))
