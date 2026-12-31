import csv
from contextlib import closing, redirect_stderr
from datetime import date
from html.parser import HTMLParser
from io import BytesIO, StringIO
import os
import json
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile
from time import perf_counter
import tracemalloc
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import httpx
from starlette.requests import ClientDisconnect

from tests.planner.flow_fixture import set_months
from planner import backup, export, web, web_download
from planner.db import open_database

TODAY = date(2026, 11, 25)
TABLES = ("accounts", "items", "recurrences", "flows", "balance_adjustments",
          "transfer_routes", "settings", "subscriptions", "subscription_billing", "edit_history", "scenarios", "scenario_changes")
MEMOS = ("=1+1", "+1", "-1", "@name", "\tvalue", "\n行", "\r行", "'prefix",
         r"\N", "", None, '架空,"引用"\r\n次行', "  =1+1", "＝1+1")


def populate(path):
    with open_database(path, today=TODAY) as connection:
        connection.executescript("""
            INSERT INTO accounts (id, code, name, active_from, active_to, floor_yen, planning, opening_on, opening_yen, version) VALUES
                (1, 'a', '=架空', '2026-11-01', NULL, -100, 1, '2026-11-01', 200, 1),
                (2, 'b', '架空B', '2026-11-01', NULL, 0, 1, NULL, NULL, 1);
            INSERT INTO items VALUES (1, 'expense', '@架空', 'expense', '2026-11-01', NULL, 'fictional-card', 1, 'card');
            INSERT INTO recurrences VALUES
                (1, 1, 1, '2026-11-01', NULL, 'monthly', '2026-11-27', 'anchor', 'none', 5, 0, 1, '');
            INSERT INTO balance_adjustments VALUES (1, 1, '2026-11-25', -3, -203, 0, NULL, 1);
            INSERT INTO transfer_routes VALUES (1, 1, 2, 1, 1, 1, 1);
            INSERT INTO flows (kind, account_id, to_account_id, forecast_on, forecast_yen)
                VALUES ('transfer', 1, 2, '2026-11-26', 3);
            INSERT INTO flows (kind, account_id, item_id, forecast_on, forecast_yen, actual_on,
                               actual_state, actual_yen)
                VALUES ('expense', 1, 1, '2026-11-25', 9, '2026-11-25', 'none', 0);
            INSERT INTO subscriptions
                (name, purpose, amount_yen, renewal_anchor, cadence, usage_frequency, card_item_id, active_from)
                VALUES ('=架空サブスク', '', 6, '2026-11-25', 'monthly', '毎日', 1, '2026-11-01');
            INSERT INTO subscription_billing (subscription_id, renewal_on, flow_id, amount_yen)
                VALUES (1, '2026-11-25', 2, 6);
            UPDATE settings SET plan_end_month = '2027-01' WHERE id = 1;
            INSERT INTO operation_receipts VALUES ('fictional', 'fictional', 'fictional', 'fictional', 1);
        """)
        connection.executemany("""
            INSERT INTO flows (kind, account_id, item_id, forecast_on, forecast_yen, memo)
            VALUES ('expense', 1, 1, '2026-11-25', 1, ?)
        """, ((memo,) for memo in MEMOS))
        set_months(connection)


def decode(field, sql_type):
    if field == r"\N":
        return None
    if sql_type == "INTEGER":
        return int(field)
    return field.removeprefix("'")


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.root / "fictional.sqlite"
        populate(self.db)

    def test_round_trip_all_tables(self):
        with TemporaryFile() as file, closing(sqlite3.connect(self.db)) as connection:
            counts = export.write_archive(self.db, file)
            with ZipFile(file) as archive:
                self.assertIsNone(archive.testzip())
                self.assertEqual(set(archive.namelist()),
                                 {"README.txt", "manifest.json", *(f"{table}.csv" for table in TABLES)})
                manifest = json.loads(archive.read("manifest.json"))
                self.assertEqual(manifest["schema_version"], 9)
                self.assertEqual(manifest["revision"], 0)
                self.assertEqual(manifest["null"], r"\N")
                for table in TABLES:
                    raw = archive.read(f"{table}.csv")
                    self.assertTrue(raw.endswith(b"\r\n"))
                    self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
                    rows = csv.reader(StringIO(raw.decode("utf-8"), newline=""))
                    columns = next(rows)
                    schema = connection.execute(f"PRAGMA table_info({table})").fetchall()
                    self.assertEqual(columns, [column[1] for column in schema])
                    encoded = list(rows)
                    order = "id"
                    original = connection.execute(f"SELECT {', '.join(columns)} FROM {table} ORDER BY {order}").fetchall()
                    self.assertEqual([tuple(decode(value, column[2]) for value, column in zip(row, schema))
                                      for row in encoded], original)
                    totals = {name: sum(row[index] for row in original if row[index] is not None)
                              for index, name in enumerate(columns) if name.endswith("_yen")}
                    self.assertEqual(manifest["tables"][table],
                                     {"columns": columns, "count": len(original), "amount_totals_yen": totals})
                    self.assertEqual(counts[table], len(original))
                    if table == "flows":
                        memos = [row[columns.index("memo")] for row in encoded[2:]]
                        self.assertEqual(memos, [
                            "'" + memo if index in {0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 13}
                            else r"\N" if memo is None else memo for index, memo in enumerate(MEMOS)
                        ])

    def test_wal_writer_commits_between_snapshot_pin_and_export(self):
        with closing(sqlite3.connect(self.db)) as writer, TemporaryFile() as file:
            writer.execute("PRAGMA journal_mode = WAL")

            def write_during_read(revision):
                self.assertEqual(revision, 0)
                with writer:
                    writer.execute("UPDATE accounts SET name = 'Changed'")
                    writer.execute("DELETE FROM flows")
                    writer.execute("UPDATE settings SET revision = 1")

            counts = export.write_archive(self.db, file, check_revision=write_during_read)
            self.assertEqual(counts["flows"], len(MEMOS) + 2)
            with ZipFile(file) as archive:
                self.assertEqual(json.loads(archive.read("manifest.json"))["revision"], 0)
                self.assertNotIn(b"Changed", archive.read("accounts.csv"))
            self.assertEqual(export.preview(self.db)[1]["flows"], 0)

    def test_cli_mode_no_overwrite_and_cleanup(self):
        target = self.root / "export.zip"
        command = [sys.executable, "-B", "-m", "planner.export", "--db", str(self.db), "--to", str(target)]
        result = subprocess.run(command, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0)
        with self.subTest(check="POSIX権限"):
            if os.name == "nt":
                self.skipTest("WindowsではPOSIX権限を判定できない")
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        original = target.read_bytes()
        result = subprocess.run(command, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 1)
        self.assertNotIn(str(self.root).encode(), result.stderr)
        self.assertEqual(target.read_bytes(), original)
        dangling = self.root / "dangling.zip"
        with self.subTest(check="シンボリックリンク"):
            try:
                dangling.symlink_to(self.root / "absent.zip")
            except (OSError, NotImplementedError):
                self.skipTest("この環境ではシンボリックリンクを作成できない")
            before = set(self.root.iterdir())
            self.assertEqual(subprocess.run([*command[:-1], str(dangling)], capture_output=True,
                                            timeout=10).returncode, 1)
            self.assertEqual(set(self.root.iterdir()), before)
        before = set(self.root.iterdir())

        with (patch.object(export.ZipFile, "namelist", return_value=[]),
              redirect_stderr(StringIO())):
            self.assertEqual(export.main(["--db", str(self.db), "--to", str(self.root / "unused.zip")]), 1)
        self.assertEqual(set(self.root.iterdir()), before)

    def test_measure_10000_rows(self):
        with open_database(self.db) as connection:
            connection.executemany("""
                INSERT INTO flows (kind, account_id, item_id, forecast_on, forecast_yen, memo)
                VALUES ('expense', 1, 1, '2026-11-25', 1, ?)
            """, (("架" * 350,) for _ in range(10_000 - len(MEMOS) - 2)))
            set_months(connection)
        with TemporaryFile() as file:
            tracemalloc.start()
            start = perf_counter()
            try:
                counts = export.write_archive(self.db, file)
                elapsed = perf_counter() - start
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            size = file.seek(0, 2)
        self.assertEqual(counts["flows"], 10_000)
        self.assertGreater(size, 10_000_000)
        self.assertLess(peak, 4 * 1024 * 1024)
        print(f"export 10000 rows: {elapsed:.3f}s, Python peak {peak / 1048576:.2f} MiB, ZIP {size} bytes")


class DownloadForms(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.forms = {}
        self.current = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form" and attrs.get("action", "").startswith("/edit/download/"):
            self.current = self.forms[attrs["action"]] = (attrs, {})
        elif tag == "input" and self.current:
            self.current[1][attrs["name"]] = attrs["value"]

    def handle_endtag(self, tag):
        if tag == "form":
            self.current = None


class DownloadTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.root / "fictional.sqlite"
        populate(self.db)

    async def test_pc_native_downloads_and_guards(self):
        base = "http://127.0.0.1:8896"
        app = web.create_app(self.db, today=TODAY)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
            page = await client.get("/settings")
            self.assertEqual(page.status_code, 200)
            self.assertIn("書き出す件数を確認", page.text)
            self.assertIn(f"<dt>取引</dt><dd>{len(MEMOS) + 2}件</dd>", page.text)
            shown = re.findall(r"<dt>(.*?)</dt>", page.text.split('id="export-heading"')[1].split("</section>")[0])
            self.assertEqual(len(set(shown)), len(TABLES))
            for name in shown:
                self.assertRegex(name, "[ぁ-んァ-ヶ一-龥]")
            forms = DownloadForms(page.text).forms
            self.assertEqual(set(forms), {"/edit/download/csv", "/edit/download/backup"})
            generations = backup.generations(self.db)
            for url, (attrs, fields) in forms.items():
                self.assertEqual(attrs["method"], "post")
                self.assertEqual(attrs["hx-boost"], "false")
                self.assertNotIn("hx-post", attrs)
                headers = {"origin": base}
                self.assertEqual((await client.get(url)).status_code, 405)
                for invalid in ({}, {"origin": "https://other.example.invalid"}):
                    self.assertEqual((await client.post(url, data=fields, headers=invalid)).status_code, 403)
                self.assertEqual((await client.post(url, data=fields | {"token": "0" * 64},
                                                    headers=headers)).status_code, 403)
                self.assertEqual((await client.post(url, data=fields,
                                                    headers=headers | {"HX-Request": "true"})).status_code, 400)
                before = set(self.root.iterdir())
                with redirect_stderr(StringIO()) as logs:
                    response = await client.post(url, data=fields, headers=headers)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertEqual(response.headers["x-accel-buffering"], "no")
                self.assertIn("form-action 'self'", response.headers["content-security-policy"])
                self.assertEqual(int(response.headers["content-length"]), len(response.content))
                kind = url.rsplit("/", 1)[1]
                self.assertEqual(logs.getvalue(), "")
                self.assertEqual(set(self.root.iterdir()), before)
                if kind == "csv":
                    self.assertRegex(response.headers["content-disposition"],
                                     r'^attachment; filename="planner-export-\d{8}-\d{4}\.zip"$')
                    with ZipFile(BytesIO(response.content)) as archive:
                        self.assertIsNone(archive.testzip())
                else:
                    self.assertRegex(response.headers["content-disposition"],
                                     r'^attachment; filename="planner-backup-\d{8}-\d{4}\.sqlite"$')
                    target = self.root / "downloaded.sqlite"
                    target.write_bytes(response.content)
                    try:
                        self.assertEqual(backup.verify(target, against=self.db, day=TODAY)[1], 0)
                    finally:
                        target.unlink()
                with patch.object(export, "MAX_BYTES", 1):
                    too_large = await client.post(url, data=fields, headers=headers)
                self.assertEqual(too_large.status_code, 413)
                self.assertNotIn("content-disposition", too_large.headers)
                self.assertNotIn(str(self.root), too_large.text)
                self.assertEqual(set(self.root.iterdir()), before)
            self.assertEqual(backup.generations(self.db), generations)
            with open_database(self.db) as connection:
                connection.execute("UPDATE settings SET revision = revision + 1")
            for url, (_, fields) in forms.items():
                self.assertEqual((await client.post(url, data=fields, headers={"origin": base})).status_code, 409)

    async def test_backup_failure_cleans_up_and_hides_path(self):
        app = web.create_app(self.db, today=TODAY)
        base = "http://127.0.0.1:8896"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
            url = "/edit/download/backup"
            _, fields = DownloadForms((await client.get("/settings")).text).forms[url]
            before = set(self.root.iterdir())
            with patch.object(backup, "_copy_database", side_effect=sqlite3.OperationalError(str(self.db))):
                response = await client.post(url, data=fields, headers={"origin": base})
            self.assertEqual(response.status_code, 503)
            self.assertNotIn(str(self.db), response.text)
            self.assertEqual(set(self.root.iterdir()), before)

    async def test_stream_closes_file_if_send_fails(self):
        for kind in ("csv", "backup"):
            response, _ = web_download.prepare(self.db, kind, "20261125-0000", lambda revision: None)

            async def send(message):
                if message["type"] == "http.response.body":
                    raise OSError("fictional disconnected client")

            with self.assertRaises(ClientDisconnect):
                await response({"type": "http", "asgi": {"spec_version": "2.4"}}, None, send)
            self.assertTrue(response.file.closed)
