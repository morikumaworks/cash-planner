import os
import shutil
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from planner import backup, launch, web
from planner.db import open_database


def crash(db, mode):
    conn = sqlite3.connect(db)
    actual_mode = conn.execute(f"PRAGMA journal_mode={mode}").fetchone()[0]
    assert actual_mode == mode.lower()
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("PRAGMA cache_size=5")
    conn.executemany(
        "INSERT INTO accounts(code,name,active_from,planning) VALUES (?,?,'2020-01-01',0)",
        [(str(i), f"saved-{i}") for i in range(50)],
    )
    conn.commit()
    if mode == "WAL":
        assert b"saved-0" not in db.read_bytes()
        assert b"saved-0" in Path(str(db) + "-wal").read_bytes()
    conn.execute("DELETE FROM settings")
    conn.execute("UPDATE accounts SET name='pending'")
    conn.executemany(
        "INSERT INTO accounts(code,name,active_from,planning) VALUES (?,?,'2020-01-01',0)",
        [(str(i), "pending" * 100) for i in range(50, 1050)],
    )
    target = db if mode == "DELETE" else Path(str(db) + "-wal")
    assert b"pending" in target.read_bytes()
    os._exit(23)


def crashed_database(root, mode):
    db = root / "planner.db"
    with open_database(db):
        pass
    result = subprocess.run([sys.executable, "-B", "-m", __name__, str(db), mode])
    if result.returncode != 23:
        raise AssertionError(result.returncode)
    return db


class CrashTests(unittest.IsolatedAsyncioTestCase):
    def check_rows(self, db):
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertEqual(conn.execute("SELECT id FROM settings").fetchall(), [(1,)])
            self.assertEqual(conn.execute("SELECT * FROM accounts ORDER BY id").fetchall(), [
                (i + 1, str(i), f"saved-{i}", "2020-01-01", None, 0, 0, None, None, 1, None)
                for i in range(50)
            ])

    async def test_recovery(self):
        for mode in ("DELETE", "WAL"):
            with TemporaryDirectory() as tmp:
                root = Path(tmp)
                crashed_database(root / "source", mode)
                entries = ("open", "launch") if mode == "DELETE" else ("open", "launch", "web", "backup")
                for entry in entries:
                    with self.subTest(mode=mode, entry=entry):
                        folder = shutil.copytree(root / "source", root / entry)
                        db = folder / "planner.db"
                        if entry == "open":
                            with open_database(db):
                                pass
                        elif entry in ("web", "launch"):
                            if entry == "launch":
                                launch.prepare(db)
                            app = web.create_app(db, port=8896)
                            transport = httpx.ASGITransport(app=app)
                            async with app.router.lifespan_context(app), httpx.AsyncClient(
                                transport=transport, base_url="http://127.0.0.1:8896") as client:
                                page = await client.get("/table")
                                self.assertEqual(page.status_code, 200)
                                self.assertIn('rel="icon"', page.text)
                        else:
                            self.check_rows(backup.create(db).path)
                        self.check_rows(db)


if __name__ == "__main__":
    crash(Path(sys.argv[1]), sys.argv[2])
