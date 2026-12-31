import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from planner import web, years
from planner.db import data_directory


class PublicTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_and_home_paths_save_years_and_serve_icon(self):
        host = "http://127.0.0.1:8896"
        with TemporaryDirectory() as tmp, patch.dict(os.environ, HOME=tmp, USERPROFILE=tmp, LOCALAPPDATA=tmp), \
                patch.object(web, "DEFAULT_DB", data_directory() / "planner.db"), patch.object(web.uvicorn, "run") as run:
            for args, folder in [([], data_directory().expanduser()), (["--db", "~/demo/planner.db"], Path(tmp) / "demo")]:
                self.assertEqual(web.main(args), 0)
                app = run.call_args.args[0]
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=host,
                                             headers={"Origin": host}) as client:
                    self.assertEqual((await client.post("/edit/years", data={"years": "5"})).status_code, 303)
                    self.assertEqual(years.read(folder / "planner.db")[0], 5)
                    page = await client.get("/table")
                    self.assertIn('rel="icon" href="/static/icon.ico"', page.text)
                    csp = dict(part.strip().split(" ", 1) for part in page.headers["Content-Security-Policy"].split(";")
                               if " " in part.strip())
                    self.assertIn("'self'", csp.get("img-src", csp["default-src"]).split())
                    icon = await client.get("/static/icon.ico")
                    self.assertEqual(icon.status_code, 200)
                    self.assertEqual(icon.content, (web.ASSETS / "static/icon.ico").read_bytes())
