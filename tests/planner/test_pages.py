"""「アプリを終了」で窓が閉じるように、画面の移動を履歴に残さないための受け口。"""
import re
import tempfile
import unittest
from pathlib import Path

import httpx

from planner.db import open_database
from planner.web import create_app

PAGE = {"Origin": "http://127.0.0.1:8896", "X-Planner-Page": "true"}


class PagesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "planner.db"
        with open_database(self.db):
            pass
        self.ended = []
        self.app = create_app(self.db, stop=lambda: self.ended.append(1))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url=PAGE["Origin"],
                                        follow_redirects=False)
        self.addAsyncCleanup(self.client.aclose)

    async def token(self):
        return re.search(r'action="/edit/stop"[^>]*>\s*<input[^>]*value="([0-9a-f]+)"', (await self.client.get("/table")).text)[1]

    async def test_a_save_names_the_next_page_instead_of_redirecting(self):
        plain = await self.client.post("/edit/years", data={"years": "3"}, headers={"Origin": PAGE["Origin"]})
        self.assertEqual((plain.status_code, plain.headers["location"]), (303, "/settings#years"))
        told = await self.client.post("/edit/years", data={"years": "4"}, headers=PAGE)
        self.assertEqual((told.status_code, told.headers["X-Planner-Location"]), (204, "/settings#years"))
        self.assertNotIn("location", told.headers)

    async def test_an_error_page_can_be_shown_by_its_own_address_and_loaded_again(self):
        plain = await self.client.post("/edit/years", data={"years": "x"}, headers={"Origin": PAGE["Origin"]})
        told = await self.client.post("/edit/years", data={"years": "x"}, headers=PAGE)
        self.assertEqual(told.status_code, 204)
        where = told.headers["X-Planner-Location"]
        for _ in range(2):
            page = await self.client.get(where)
            self.assertEqual((page.status_code, page.text), (422, plain.text))
            self.assertEqual(page.headers["Cache-Control"], "no-store")
        for _ in range(10):
            await self.client.post("/edit/years", data={"years": "x"}, headers=PAGE)
        self.assertEqual((await self.client.get(where)).status_code, 404)

    async def test_a_refused_origin_stays_refused(self):
        told = await self.client.post("/edit/years", data={"years": "4"},
                                headers={"Origin": "http://example.invalid", "X-Planner-Page": "true"})
        self.assertEqual((await self.client.get(told.headers["X-Planner-Location"])).status_code, 403)

    async def test_a_download_is_passed_on(self):
        page = (await self.client.get("/settings")).text
        form = re.search(r'<form method="post" action="/edit/download/csv".*?</form>', page, re.S)[0]
        fields = dict(re.findall(r'name="([^"]+)" value="([^"]*)"', form))
        answer = await self.client.post("/edit/download/csv", data=fields, headers=PAGE)
        self.assertEqual(answer.status_code, 200)
        self.assertIn("attachment", answer.headers["Content-Disposition"])

    async def test_a_backup_that_is_asked_for_again_is_made_once(self):
        page = (await self.client.get("/settings")).text
        key = re.search(r'action="/edit/backup[^"]*">\s*<input type="hidden" name="key" value="([0-9a-f]+)"', page)[1]
        count = lambda: len(list(self.db.parent.rglob("*_manual_*")))
        before = count()
        for headers in (PAGE, PAGE, {"Origin": PAGE["Origin"]}):
            await self.client.post("/edit/backup", data={"key": key}, headers=headers)
        self.assertEqual(count(), before + 1)
        again = re.search(r'action="/edit/backup[^"]*">\s*<input type="hidden" name="key" value="([0-9a-f]+)"',
                          (await self.client.get("/settings")).text)[1]
        await self.client.post("/edit/backup", data={"key": again}, headers=PAGE)
        self.assertEqual(count(), before + 2)

    async def test_the_end_is_told_directly(self):
        answer = await self.client.post("/edit/stop", data={"token": await self.token()}, headers=PAGE)
        self.assertEqual(answer.status_code, 200)
        self.assertIn("この窓は閉じて大丈夫です", answer.text)
        self.assertEqual(self.ended, [1])

    async def test_the_file_comes_before_every_other_script(self):
        for path in ("/table", "/items", "/daily", "/settings", "/scenarios", "/history", "/shown/none"):
            scripts = re.findall(r'<script src="([^"]+)"', (await self.client.get(path)).text)
            self.assertEqual(scripts[0], "/static/pages.js", path)
