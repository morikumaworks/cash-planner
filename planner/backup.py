"""Validated SQLite generations, non-overwriting restore and aggregate verification."""

import argparse
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import stat
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from .compat import TOKYO, backup_lock, broad_permissions, sync_directory as _sync_directory

from . import Balance, calculate
from .db import (
    DatabaseError, _connect, _database_operation, _database_path, _future_actuals,
    _SCHEMA_VERSION, _validate, _version, business_day,
)
from .loading import read_planner_data

KINDS = {"daily": "日次", "manual": "手動", "growth": "年の追加前",
         "restore": "復元前"}
DAILY_LIMIT = 7
MILESTONE_LIMIT = 10
LABEL = r"[a-zA-Z0-9_-]{1,32}"
FAILURE = "バックアップを作成できませんでした。"
CLEANUP_FAILURE = "古い世代を整理できませんでした。"


@dataclass(frozen=True)
class BackupResult:
    path: Path
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class Generation:
    timestamp: datetime
    kind: str
    size: int | None
    counts: dict[str, int] | None
    deferred: bool = False
    id: str = ""
    living_funds: Balance | None = None


def _directory(db):
    return db.parent / "backups"


def _prefix(db):
    return "planner-" + sha256(os.fsencode(db.name)).hexdigest()


def _generations(db):
    pattern = re.compile(
        rf"{_prefix(db)}_([0-9]{{8}}T[0-9]{{12}})_({'|'.join(KINDS)})_[a-f0-9]{{32}}(?:\.{LABEL})?\.sqlite"
    )
    directory = _directory(db)
    if directory.is_symlink():
        raise DatabaseError("バックアップフォルダを確認してください。")
    if not directory.exists():
        return []
    result = []
    for path in directory.iterdir():
        match = pattern.fullmatch(path.name)
        if not match or path.is_symlink() or not path.is_file():
            continue
        try:
            stamp = datetime.strptime(match[1], "%Y%m%dT%H%M%S%f").replace(tzinfo=TOKYO)
        except ValueError:
            continue
        result.append((stamp, match[2], path))
    return sorted(result, reverse=True)


def generation_id(file):
    return file.name.split("_")[3][:32]


def _living_funds(file, day):
    """Living funds on the day of the backup."""
    with _snapshot(file) as connection:
        if _version(connection) != _SCHEMA_VERSION:
            return None
        data = read_planner_data(connection)
    day = min(day, data.plan_end)
    return calculate(data.accounts, data.flows, data.adjustments, today=day,
                     display_start=day, plan_end=day).living_funds[day]


def _config_path(db):
    return db.with_name(db.name + ".backup.json")


def _settings(db):
    try:
        path = _config_path(db)
        mode = path.lstat().st_mode
        if not stat.S_ISREG(mode) or broad_permissions(mode):
            raise ValueError
        with path.open(encoding="utf-8") as file:
            contents = file.read(4097)
        if len(contents) > 4096:
            raise ValueError
        options = json.loads(contents)
        if not isinstance(options, dict):
            raise ValueError
        # Ignore unused keys so existing settings files still work.
        limit = options.get("milestone_limit", MILESTONE_LIMIT)
        if type(limit) is not int or limit < 1:
            raise ValueError
        return limit
    except FileNotFoundError:
        return MILESTONE_LIMIT
    except (OSError, ValueError, RuntimeError):
        raise DatabaseError("バックアップ設定を読み取れません。") from None


def permission_warning(path):
    with _database_operation("保存先の権限を確認できませんでした。"):
        db = _database_path(path)
        directory = _directory(db)
        paths = [db, db.parent, directory]
        paths.extend(db.with_name(db.name + suffix) for suffix in ("-wal", "-shm", "-journal"))
        if directory.is_dir() and not directory.is_symlink():
            paths.extend(file for _, _, file in _generations(db))
        for entry in paths:
            try:
                if broad_permissions(entry.stat().st_mode):
                    return "DBまたはバックアップの権限を確認してください（フォルダ700、ファイル600）。"
            except FileNotFoundError:
                continue
    return ""


@contextmanager
def _snapshot(path):
    with closing(_connect(path, "ro")) as connection:
        connection.execute("BEGIN")
        yield connection


def _tables(connection):
    return [name for name, in connection.execute(
        "SELECT name FROM sqlite_schema WHERE type = 'table' ORDER BY name"
    )]


def _counts(connection):
    return {name: connection.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
            for name in _tables(connection)}


def _inspect(connection, *, expected_version=None):
    version = _version(connection)
    if version != _SCHEMA_VERSION or (
        expected_version is not None and version != expected_version
    ):
        raise DatabaseError("データベースの版に対応していません。")
    _validate(connection)
    return version, _counts(connection)


def _inspect_file(path, *, expected_version=None):
    with _snapshot(path) as connection:
        return _inspect(connection, expected_version=expected_version)


def generations(path):
    with _database_operation("世代の一覧を読み取れませんでした。"):
        rows = []
        for stamp, kind, file in _generations(_database_path(path)):
            try:
                size = file.stat().st_size
                counts = _generation_counts(file)
                funds = _living_funds(file, stamp.date()) if counts is not None else None
            except (OSError, sqlite3.Error):
                rows.append(Generation(stamp, kind, None, None, deferred=True, id=generation_id(file)))
            else:
                rows.append(Generation(stamp, kind, size, counts, id=generation_id(file), living_funds=funds))
        return rows


def _exists(path):
    return os.path.lexists(path) or any(
        os.path.lexists(path.with_name(path.name + suffix)) for suffix in ("-wal", "-shm", "-journal")
    )


def _publish(temporary, target):
    with temporary.open("r+b") as file:
        os.fsync(file.fileno())
    os.link(temporary, target)
    try:
        _sync_directory(target.parent)
    except OSError:
        target.unlink()
        raise


def _copy_database(source, temporary):
    with closing(_connect(temporary, "rw")) as destination:
        # A pinned read transaction keeps counts and copied pages on the same WAL snapshot.
        source.backup(destination)
        destination.execute("PRAGMA journal_mode = DELETE")


def _checked_copy(source, target, *, expected_version=None, compare=None, before_copy=None):
    if _exists(target):
        raise DatabaseError("指定先に既存のファイルがあります。")
    with TemporaryDirectory(prefix=".planner-tmp-", dir=target.parent) as directory:
        temporary = Path(directory) / "database"
        temporary.touch(mode=0o600, exist_ok=False)
        with _snapshot(source) as original:
            if before_copy is not None:
                before_copy(original)
            version, counts = _inspect(original, expected_version=expected_version)
            _copy_database(original, temporary)
            with _snapshot(temporary) as copied:
                if _inspect(copied, expected_version=version)[1] != counts:
                    raise DatabaseError("バックアップの件数が一致しません。")
                result = compare(original, copied, version) if compare is not None else (version, counts)
        _publish(temporary, target)
    return result


def _generation_counts(file, *, expected_version=None):
    try:
        _, counts = _inspect_file(file, expected_version=expected_version)
        return counts
    except DatabaseError:
        return None
    except sqlite3.DatabaseError as error:
        if getattr(error, "sqlite_errorcode", 0) & 0xFF in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            return None
        raise


def _prune(db, daily, limit, newest):
    group = [(kind, file) for _, kind, file in _generations(db) if (kind == "daily") == daily]
    if len(group) <= limit:
        return ()
    kept = 1
    deferred = False
    for _, file in group:
        if file == newest:
            continue
        try:
            counts = _generation_counts(file)
        except (OSError, sqlite3.Error):
            deferred = True
            continue
        if kept < limit and counts is not None:
            kept += 1
        else:
            file.unlink()
    return ("一時的に読み取れない控えの整理を保留しました。",) if deferred else ()


def create(path, *, kind="manual", label=None, day=None, expected_version=None):
    """Return None when a healthy daily generation already exists."""
    with _database_operation(FAILURE):
        if kind not in KINDS or (label is not None and not re.fullmatch(LABEL, label)):
            raise DatabaseError("バックアップの種類またはラベルが無効です。")
        db = _database_path(path)
        if not db.is_file():
            raise DatabaseError("データベースが見つかりません。")
        directory = _directory(db)
        if directory.is_symlink():
            raise DatabaseError("バックアップフォルダを確認してください。")
        directory.mkdir(mode=0o700, exist_ok=True)
        with backup_lock(directory):
            now = datetime.now(TOKYO)
            day = now.date() if day is None else day
            if kind == "daily":
                expected_version = _SCHEMA_VERSION
                for stamp, category, file in _generations(db):
                    if stamp.date() == day and category == kind:
                        try:
                            if _generation_counts(file, expected_version=expected_version) is not None:
                                return None
                        except (OSError, sqlite3.Error):
                            continue
            stamp = datetime.combine(day, now.time()).strftime("%Y%m%dT%H%M%S%f")
            suffix = f".{label}" if label else ""
            target = directory / f"{_prefix(db)}_{stamp}_{kind}_{uuid4().hex}{suffix}.sqlite"
            _checked_copy(db, target, expected_version=expected_version)
            warnings = []
            try:
                limit = _settings(db)
            except DatabaseError as error:
                warnings.append(str(error))
                limit = None
            retention = DAILY_LIMIT if kind == "daily" else limit
            if retention is not None:
                try:
                    warnings.extend(_prune(db, kind == "daily", retention, target))
                except (OSError, DatabaseError):
                    warnings.append(CLEANUP_FAILURE)
            return BackupResult(target, tuple(warnings))


def _comparison_values(connection, version, day):
    values = {("version",): version,
              ("application",): connection.execute("PRAGMA application_id").fetchone()[0]}
    for table in _tables(connection):
        columns = [column[1] for column in connection.execute(f'PRAGMA table_info("{table}")')]
        amounts = {i: 0 for i, name in enumerate(columns) if name.endswith("_yen")}
        order = ", ".join(str(i) for i in range(1, len(columns) + 1))
        digest = sha256()
        count = 0
        for row in connection.execute(f'SELECT * FROM "{table}" ORDER BY {order}'):
            digest.update(repr(row).encode("utf-8"))
            digest.update(b"\n")
            count += 1
            for index in amounts:
                amounts[index] += row[index] or 0
        values["count", table] = count
        values["rows", table] = digest.digest()
        values.update({("sum", table, columns[i]): total for i, total in amounts.items()})

    values.update(_derived_values(connection, day))
    return values


def _derived_values(connection, day):
    if _future_actuals(connection, day):
        raise DatabaseError("基準日より後の実績または残高合わせがあります。")
    data = read_planner_data(connection)
    plan = calculate(data.accounts, data.flows, data.adjustments, today=day,
                     display_start=min(day, data.plan_end), plan_end=max(day, data.plan_end))
    values = {("balance", on, account): cell.balance
              for on, cells in plan.cells.items() for account, cell in cells.items()}
    values.update({("living_funds", on): balance for on, balance in plan.living_funds.items()})
    return values


def _compare(left, right, left_version, right_version, day):
    first = _comparison_values(left, left_version, day)
    second = _comparison_values(right, right_version, day)
    keys = first.keys() | second.keys()
    equal = sum(key in first and key in second and first[key] == second[key] for key in keys)
    return equal, len(keys) - equal


def restore(source, destination, *, day=None):
    with _database_operation("データベースを復元できませんでした。"):
        day = business_day() if day is None else day

        def compare(left, right, version):
            result = _compare(left, right, version, version, day)
            if result[1]:
                raise DatabaseError("照合が一致しないため、復元を中止しました。")
            return result

        raw = Path(destination).expanduser().absolute()
        _database_path(raw)
        # Preserve the final component so even a dangling symlink counts as existing.
        target = raw.parent.resolve() / raw.name
        return _checked_copy(_database_path(source), target, compare=compare)


def verify(file, *, against=None, day=None):
    with _database_operation("データベースを照合できませんでした。"):
        day = business_day() if day is None else day
        with _snapshot(_database_path(file)) as left:
            version, _ = _inspect(left)
            if against is None:
                return len(_comparison_values(left, version, day)), 0
            with _snapshot(_database_path(against)) as right:
                other_version, _ = _inspect(right)
                return _compare(left, right, version, other_version, day)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(2, "引数が無効です。\n")


def main(argv=None):
    parser = _Parser(description="資金計画データベースのバックアップ・復元・照合")
    subparsers = parser.add_subparsers(dest="action", required=True)
    create_parser = subparsers.add_parser("create")
    create_parser.add_argument("--db", required=True)
    create_parser.add_argument("--label")
    restore_parser = subparsers.add_parser("restore")
    restore_parser.add_argument("--from", dest="source", required=True)
    restore_parser.add_argument("--to", required=True)
    verify_parser = subparsers.add_parser("verify")
    verify_parser.add_argument("--file", required=True)
    verify_parser.add_argument("--against")
    args = parser.parse_args(argv)
    try:
        if args.action == "create":
            result = create(args.db, label=args.label)
            print("バックアップを作成しました。")
            for warning in result.warnings:
                print(warning, file=sys.stderr)
            return 0
        if args.action == "restore":
            equal, different = restore(args.source, args.to)
            print("復元済み（件数・残高を照合し、版・外部キー・整合性を検査）。")
        else:
            equal, different = verify(args.file, against=args.against)
        print(f"一致 {equal}件 / 不一致 {different}件")
        return int(bool(different))
    except DatabaseError as error:
        if args.action == "verify":
            print("一致 0件 / 不一致 1件")
        else:
            print(error, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


def _interrupt(signum, frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _interrupt)
    raise SystemExit(main())
