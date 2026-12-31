"""Look at the real pages in a real browser, opened as from the desktop: nothing to press may lie on top of another."""

import asyncio
import json
import os
import shutil
import socket
import subprocess
import threading
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep

import uvicorn

from tests.planner.flow_fixture import set_months
from planner.db import open_database
from planner.web import create_app

TODAY = date(2026, 12, 27)
CHROME = shutil.which("google-chrome") or shutil.which("chromium") or next(
    (str(path) for name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA") if os.environ.get(name)
     for path in [Path(os.environ[name]) / "Google/Chrome/Application/chrome.exe"] if path.exists()), None)
PAGES = ("/table", "/items", "/", "/daily", "/overview", "/recurrences", "/subscriptions", "/settings", "/scenarios",
         "/history")
# 1100, 1280 and 1920 as they are, and enlarged to 125% and 150%.
WIDTHS = sorted({round(width / zoom) for width in (1100, 1280, 1920) for zoom in (1, 1.25, 1.5)} | {851, 850, 600})
LOOK = """
const pages = %s, widths = %s, long = "↶ 元に戻す：残りを予定どおりにした（2件）と、とても長い名前の操作をまとめて直した（128件）";
const sleep = ms => new Promise(done => setTimeout(done, ms));
function overlaps(doc) {
  const seen = [...doc.querySelectorAll("a, button, summary, input, select, textarea")].filter(node =>
    !node.closest(".table-scroll, table, dialog:not([open])") && node.checkVisibility({visibilityProperty: true}));
  const box = node => node.getBoundingClientRect(), found = [];
  seen.forEach((a, i) => seen.slice(i + 1).forEach(b => {
    const p = box(a), q = box(b);
    if (!a.contains(b) && !b.contains(a) && Math.min(p.right, q.right) - Math.max(p.left, q.left) > 1
        && Math.min(p.bottom, q.bottom) - Math.max(p.top, q.top) > 1) found.push(a.textContent.trim() + " × " + b.textContent.trim());
  }));
  // Something invisible may lie on top as well.
  for (const node of doc.querySelectorAll(".stop button, .tabs > a, .tabs summary, .tabs .more[open] > div :is(a, button)")) {
    const at = box(node), top = doc.elementFromPoint(at.x + at.width / 2, at.y + at.height / 2);
    if (!node.contains(top)) found.push(node.textContent.trim() + " に届かない");
  }
  return {found, names: seen.map(node => node.textContent.trim())};
}
addEventListener("load", async () => {
  const out = [], frame = document.querySelector("iframe");
  try {
    for (const page of pages) {
      await new Promise(done => { frame.onload = done; frame.src = page; });
      const doc = frame.contentDocument;
      for (let i = 0; i < 100 && doc.querySelector("#sheet, #items") && !doc.querySelector("#undo-menu > *, .hint > .undo"); i++) await sleep(50);
      const sheet = doc.querySelector("#sheet, #items"), menu = doc.querySelector(".more"), undo = doc.querySelector("#undo-menu > *");
      if (sheet) out.push({page, lines: [...doc.querySelectorAll(".month-line, .year-line")].map(line => line.textContent)});
      const jump = [...doc.querySelectorAll("#sheet button")].find(button => button.textContent === "その日へ");
      if (jump) {  // The line of the month must not cover the day.
        frame.style.width = "1280px";
        frame.style.height = "400px";
        await sleep(100);
        jump.click();
        await sleep(100);
        const day = doc.getElementById("2027-06-10").firstChild, at = day.getBoundingClientRect();
        const shown = [at.top + 3, at.bottom - 3].every(y => day.contains(doc.elementFromPoint(at.left + 20, y)));
        const month = [...doc.querySelectorAll(".month-line")].findLast(line =>
          line.firstChild.getBoundingClientRect().bottom <= at.top + 2).textContent;
        out.push({page, jump: [shown, month]});
      }
      if (sheet) {  // Far down, the month or the year in view is still told under the heads, and nothing else shows there.
        const area = doc.querySelector(".table-scroll"), lines = new Set();
        frame.style.width = "1280px";
        frame.style.height = "400px";
        await sleep(100);
        for (let y = 0; y < area.scrollHeight - area.clientHeight; y += 7) {
          area.scrollTop = y;
          const under = area.querySelector("thead tr:last-child > *").getBoundingClientRect().bottom;
          lines.add(Boolean(doc.elementFromPoint(area.getBoundingClientRect().left + 20, under + 8).closest(".month-line, .year-line")));
        }
        out.push({page, told: [...lines]});
        area.scrollTop = 0;
        frame.style.height = "720px";
      }
      for (const text of undo ? ["", long] : [""]) {
        if (text) undo.textContent = text;
        // A failure is told until the next action, so it must not hide a button either.
        const told = sheet && doc.querySelector("#sheet > [role=status], #items > [role=status]");
        if (told) {
          told.textContent = "保存しました。 移動を再計算できません。保存済みの残高です。画面を読み直してください。";
          const area = doc.querySelector(".table-scroll");
          for (const [width, height] of [[1280, 720], [733, 533]]) {  // Nor the last day, nor what is below the table.
            frame.style.width = width + "px";
            frame.style.height = height + "px";
            await sleep(100);
            area.scrollTop = area.scrollHeight;
            const under = told.getBoundingClientRect();
            out.push({page, last: [area.getBoundingClientRect().bottom <= under.top + 1, ...[...told.parentNode.children].slice(
              [...told.parentNode.children].indexOf(told) + 1).filter(node => node.checkVisibility()).map(node =>
              node.getBoundingClientRect().top >= under.bottom - 1)]});
            area.scrollTop = 0;
          }
          frame.style.height = "720px";
        }
        for (const width of widths) {
          frame.style.width = width + "px";
          await sleep(40);
          if (menu) {  // Every line of the menu can be pressed, and none runs out of the window.
            menu.open = true;
            const lines = [...menu.querySelectorAll("div a, div button")];
            const missing = overlaps(doc).found.filter(line => line.includes("届かない"));
            out.push({page, width, menu: lines.at(-1).textContent.trim(), bad: [...missing, ...lines.filter(line =>
              line.getBoundingClientRect().right > width).map(line => line.textContent.trim() + " がはみ出す")]});
            menu.open = false;
          }
          out.push({page, width, long: text === long, ...overlaps(doc)});
        }
      }
    }
  } catch (error) { out.push({error: String(error)}); }
  await fetch("/layout-result", {method: "POST", body: JSON.stringify(out)});
});
"""


@unittest.skipUnless(CHROME, "Chrome がない")
class Layout(unittest.TestCase):
    def test_nothing_to_press_lies_on_top_of_another(self):
        root = Path(self.enterContext(TemporaryDirectory(ignore_cleanup_errors=True)))
        with open_database(root / "test.sqlite", today=TODAY) as db, db:
            db.execute("""INSERT INTO accounts(id,code,name,active_from,planning,opening_on,opening_yen)
                          VALUES (1,'a','架空甲','2026-01-01',1,'2026-12-01',1000)""")
            db.execute("INSERT INTO items(id,code,name,kind,active_from) VALUES (1,'i','家賃','expense','2026-01-01')")
            db.execute("""INSERT INTO flows(kind,item_id,account_id,forecast_on,forecast_yen,origin)
                          VALUES ('expense',1,1,'2027-06-10',5000,'manual')""")
            set_months(db)
            db.executemany("""INSERT INTO flows(kind,item_id,account_id,forecast_on,forecast_yen,origin)
                              VALUES ('expense',1,1,?,1,'manual')""", [(f"2027-{m:02}-{d:02}",) for m in (2, 3, 7, 8) for d in range(1, 29)])
            set_months(db)
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        done, result = threading.Event(), []
        pages = create_app(root / "test.sqlite", port=port, today=TODAY, stop=lambda: None)

        async def app(scope, receive, send):
            """The application, except for the page that holds it in a frame of any width."""
            path = scope.get("path")
            if path not in ("/layout", "/layout.js", "/layout-result"):
                async def framed(message):
                    if "headers" in message:
                        message["headers"] = [(key, value.replace(b"frame-ancestors 'none'", b"frame-ancestors 'self'"))
                                              for key, value in message["headers"]]
                    await send(message)
                return await pages(scope, receive, framed)
            body, kind = b"", b"text/html; charset=utf-8"
            if path == "/layout":
                body = b'<!doctype html><script src="/layout.js"></script><iframe style="height:720px;border:0"></iframe>'
            elif path == "/layout.js":
                body, kind = (LOOK % (json.dumps(PAGES), json.dumps(WIDTHS))).encode(), b"text/javascript; charset=utf-8"
            else:
                sent, more = b"", True
                while more:
                    message = await receive()
                    sent, more = sent + message.get("body", b""), message.get("more_body", False)
                result.extend(json.loads(sent))
                done.set()
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", kind)]})
            await send({"type": "http.response.body", "body": body})

        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_config=None, ws="none"))
        thread = threading.Thread(target=lambda: asyncio.run(server.serve()), daemon=True)
        thread.start()
        for _ in range(200):
            if server.started:
                break
            sleep(.05)
        self.assertTrue(server.started, "試験用のサーバーが始まらない")
        chrome = subprocess.Popen(
            [CHROME, "--headless=new", f"--user-data-dir={root / 'chrome'}", "--no-first-run", "--disable-extensions",
             "--disable-background-networking", "--disable-sync", "--disable-component-update", "--remote-debugging-port=0",
             "--window-size=2000,900", f"http://127.0.0.1:{port}/layout"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            self.assertTrue(done.wait(90), "ブラウザから結果が来ない")
        finally:
            server.should_exit = True
            chrome.terminate()
            chrome.wait(15)
            thread.join(15)
        self.assertEqual([one["error"] for one in result if "error" in one], [])
        self.assertEqual({one["page"] for one in result}, set(PAGES))
        self.assertEqual({one["page"]: one["lines"][:4] for one in result if "lines" in one},
                         {"/table": ["2026年12月", "2027年2月", "2027年3月", "2027年6月"],
                          "/items": ["2026年", "2027年", "2028年", "2029年"]})
        self.assertEqual([one["jump"] for one in result if "jump" in one], [[True, "2027年6月"]])
        self.assertEqual([one["told"] for one in result if "told" in one], [[True], [True]])
        self.assertEqual([one for one in result if "last" in one and not all(one["last"])], [])
        menus = [one for one in result if "menu" in one]
        self.assertEqual({one["page"] for one in menus}, set(PAGES) - {"/scenarios", "/history"})
        own = {"/table", "/items"}  # There it stands above the table, and only there.
        self.assertEqual([one for one in menus if one["bad"] or one["menu"].startswith("↶ 元に戻す") == (one["page"] in own)], [])
        result = [one for one in result if "found" in one]
        for one in result:
            self.assertEqual([name for name in one["names"] if "元に戻す" in name], ["↶ 元に戻す"] * (one["page"] in own), one["page"])
        for one in result:
            if one["page"] not in ("/scenarios", "/history"):  # These lead back to the pages with the button.
                self.assertIn("アプリを終了", one["names"], one["page"])
            else:
                self.assertIn({"/scenarios": "見通しへ", "/history": "設定に戻る"}[one["page"]], one["names"])
        found = sorted({f"{one['page']} 幅{one['width']}{' 長い文' * one['long']}：{pair}"
                        for one in result for pair in one["found"]})
        self.assertFalse(found, "\n" + "\n".join(found))


if __name__ == "__main__":
    unittest.main()
