"""Write and verify a portable CSV archive from one SQLite read transaction."""

import csv
from datetime import datetime
import json
import os
from pathlib import Path
import signal
import sys
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

from .compat import TOKYO, private_file
from .backup import _Parser, _interrupt, _publish, _snapshot
from .db import (
    DatabaseError, _SCHEMA_VERSION, _database_operation, _database_path, _make_parents, _version, data_directory,
)

TABLES = ("accounts", "items", "recurrences", "flows", "balance_adjustments",
          "transfer_routes", "settings", "subscriptions", "subscription_billing",
          "edit_history", "scenarios", "scenario_changes")
NAMES = dict(zip(TABLES, (
    "口座", "項目", "定期登録", "取引", "残高合わせ", "移動の設定", "アプリの設定", "サブスク", "サブスクの請求",
    "変更履歴", "試算", "試算の条件"), strict=True))  # Only for the screen.
MAX_BYTES = 200_000_000
FAILURE = "CSVを書き出せませんでした。"
README = """UTF-8（BOMなし）・CRLF・ヘッダー付きCSVです。
フィールドはCSVとして読み取り、改行や引用符も保持してください。
フィールド全体が \\N なら NULL です。空文字列や数値の0と区別します。
先頭がアポストロフィのフィールドは、先頭のアポストロフィ1文字を除くと元の値に戻ります。
数式化を防ぐため、危険な先頭文字を持つ文字列や、アポストロフィ・バックスラッシュ
で始まる文字列にはアポストロフィを付けてあります。数値と日付はそのままです。
manifest.json の金額合計は列ごとの整数和（符号を保持、NULLは除外）です。
CSVは照合・閲覧用です。アプリの復元はSQLiteの控えで行ってください。
""".replace("\n", "\r\n").encode("utf-8")


class SizeLimit(DatabaseError):
    """A download exceeds the configured file size limit."""


def check_size(size):
    if size > MAX_BYTES:
        raise SizeLimit("ファイルが上限（200 MB）を超えています。")


def revision(connection):
    if _version(connection) != _SCHEMA_VERSION:
        raise DatabaseError("データベースの版に対応していません。")
    row = connection.execute("SELECT revision FROM settings WHERE id = 1").fetchone()
    if row is None:
        raise DatabaseError("データベースの設定を確認できません。")
    return row[0]


def preview(path):
    with _database_operation(FAILURE), _snapshot(_database_path(path)) as connection:
        return revision(connection), {
            table: connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in TABLES
        }


def _field(value):
    if value is None:
        return r"\N"
    if isinstance(value, str) and (
        value.startswith(("'", "\\", "\t", "\r", "\n"))
        or value.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠"))
    ):
        return "'" + value
    return value


class _CsvBytes:
    def write(self, text):
        return text.encode("utf-8")


def _table(connection, table, process):
    order = "coalesce(position, id), id" if table == "accounts" else (
        "subscription_id, renewal_on" if table == "subscription_billing" else "id"
    )
    rows = connection.execute(f"SELECT * FROM {table} ORDER BY {order}")
    columns = [column[0] for column in rows.description]
    amounts = {index: 0 for index, name in enumerate(columns) if name.endswith("_yen")}
    encode = csv.writer(_CsvBytes(), lineterminator="\r\n").writerow
    process(encode(columns))
    count = 0
    for row in rows:
        count += 1
        for index in amounts:
            if row[index] is not None:
                amounts[index] += row[index]
        process(encode(map(_field, row)))
    return {"columns": columns, "count": count,
            "amount_totals_yen": {columns[index]: total for index, total in amounts.items()}}


def write_archive(path, file, *, check_revision=None):
    """Fill a seekable temporary file and verify it before returning its counts."""
    with _database_operation(FAILURE), _snapshot(_database_path(path)) as connection:
        current = revision(connection)
        if check_revision is not None:
            check_revision(current)
        manifest = {"schema_version": _SCHEMA_VERSION, "revision": current, "null": r"\N", "tables": {}}
        # Stored members keep the size bound applicable to both the ZIP and its contents.
        with ZipFile(file, "w") as archive:
            for table in TABLES:
                with archive.open(f"{table}.csv", "w") as member:
                    def write(row):
                        check_size(file.tell() + len(row))
                        member.write(row)

                    manifest["tables"][table] = _table(connection, table, write)
            manifest_bytes = (json.dumps(manifest, indent=2) + "\n").encode("utf-8")
            archive.writestr("manifest.json", manifest_bytes)
            archive.writestr("README.txt", README)
        check_size(file.tell())

        # Comparing each encoded row also checks every nullable value and signed sum.
        # Reading every member to EOF exercises ZIP's CRC checks.
        try:
            with ZipFile(file) as archive:
                expected = [f"{table}.csv" for table in TABLES] + ["manifest.json", "README.txt"]
                if archive.namelist() != expected:
                    raise DatabaseError(FAILURE)
                for table in TABLES:
                    with archive.open(f"{table}.csv") as member:
                        def verify(row):
                            if member.read(len(row)) != row:
                                raise DatabaseError(FAILURE)

                        if _table(connection, table, verify) != manifest["tables"][table] or member.read(1):
                            raise DatabaseError(FAILURE)
                if archive.read("manifest.json") != manifest_bytes or archive.read("README.txt") != README:
                    raise DatabaseError(FAILURE)
        except BadZipFile:
            raise DatabaseError(FAILURE) from None
    file.seek(0)
    return {table: info["count"] for table, info in manifest["tables"].items()}


def main(argv=None):
    parser = _Parser(description="資金計画データをCSVのZIPに書き出す")
    parser.add_argument("--db", required=True, metavar="PATH")
    parser.add_argument("--to", metavar="NEWFILE")
    args = parser.parse_args(argv)
    try:
        if args.to is None:
            folder = data_directory().expanduser() / "exports"
            _make_parents(folder)
            args.to = folder / f"planner-export-{datetime.now(TOKYO):%Y%m%d-%H%M%S}.zip"
        destination = Path(args.to).expanduser().absolute()
        _database_path(destination)
        if os.path.lexists(destination):
            raise FileExistsError
        with TemporaryDirectory(prefix=".planner-export-", dir=destination.parent) as directory:
            temporary = Path(directory) / "export.zip"
            with open(
                temporary, "x+b", opener=lambda name, flags: os.open(name, flags, 0o600)
            ) as file:
                private_file(file.fileno())
                write_archive(args.db, file)
            _publish(temporary, destination)
    except FileExistsError:
        print("指定先に既存のファイルがあります。", file=sys.stderr)
        return 1
    except SizeLimit as error:
        print(error, file=sys.stderr)
        return 1
    except (DatabaseError, OSError, RuntimeError, ValueError):
        print(FAILURE, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    print("CSVを書き出しました。")
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _interrupt)
    raise SystemExit(main())
