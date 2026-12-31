"""Exercise the PC entry point and the Windows filesystem branch on Linux."""

from contextlib import redirect_stderr
from datetime import date, timedelta
from io import StringIO
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from planner import backup, compat, export, web
from planner.db import open_database
from planner.web_edit import build_changes, FormError


class PcTests(unittest.TestCase):
    def test_local_only_options(self):
        for option in ("--uds", "--allowed-host", "--origin"):
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
                web.main(["--db", "unused", option, "unused"])
            self.assertEqual(error.exception.code, 2)

    def test_item_categories(self):
        for kind in ("income", "expense"):
            for category in ("salary", "bonus", "side", "loan", "saving", "card", "extra", "other"):
                form = dict(op="item", name="架空", key="example", kind=kind, category=category)
                allowed = ("salary", "bonus", "side") if kind == "income" else ("loan", "saving", "card")
                if category in (*allowed, "extra", "other"):
                    changes, _ = build_changes(None, None, "item", None, form)
                    self.assertEqual(changes[0].values["category"], category)
                    self.assertEqual(bool(changes[0].values.get("card_code")), category == "card")
                else:
                    with self.assertRaises(FormError):
                        build_changes(None, None, "item", None, form)

    def test_windows_backup_and_export(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        db = root / "架空.sqlite"
        day = date(2026, 11, 24)
        crt = Mock(LK_LOCK=1, LK_UNLCK=0)
        with (patch.object(compat, "WINDOWS", True), patch.dict(sys.modules, msvcrt=crt),
              patch.object(compat.os, "O_BINARY", 0, create=True)):
            self.assertEqual(compat.TOKYO.utcoffset(None), timedelta(hours=9))
            with open_database(db, today=day) as connection:
                connection.execute("""INSERT INTO items(code,name,kind,active_from,category)
                                      VALUES ('example','架空','income','2026-01-01','salary')""")
            result = backup.create(db, day=day)
            self.assertEqual([call.args[1:] for call in crt.locking.call_args_list], [(1, 1), (0, 1)])
            self.assertEqual(backup.restore(result.path, root / "copy.sqlite", day=day)[1], 0)
            with open_database(db, today=day) as connection:
                connection.execute("UPDATE items SET category='bonus'")
            self.assertGreater(backup.verify(db, against=result.path, day=day)[1], 0)
            self.assertEqual(export.main(["--db", str(db), "--to", str(root / "archive.zip")]), 0)
