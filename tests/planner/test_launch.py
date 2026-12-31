"""One click starts one server; every failure says what to do next."""

from functools import cached_property
from contextlib import closing, redirect_stdout
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
import os
from pathlib import Path, PureWindowsPath
import re
import socket
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import urlencode

from planner import backup, db, export, launch, setup_pc


ROOT = Path(__file__).resolve().parents[2]


def free_port():
    with closing(socket.socket()) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class PureWindowsFile(PureWindowsPath):
    """A path of a PC that is not there."""

    exists = True

    def is_file(self):
        return self.exists


class LaunchTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory())) / "架空 の フォルダ"
        self.messages = []

    @cached_property
    def port(self):
        return free_port()

    def request(self, method, path, body=None, headers=None):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=10)
        with closing(connection):
            connection.request(method, path, body, headers or {})
            response = connection.getresponse()
            return response.status, response.read().decode()

    def stop(self, token=None, origin=None):
        if token is None:
            token = re.search(r'action="/edit/stop".*?value="([0-9a-f]{64})"', self.request("GET", "/")[1], re.S)[1]
        return self.request("POST", "/edit/stop", urlencode({"token": token}), {
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": origin or f"http://127.0.0.1:{self.port}"})

    def start(self):
        """Run the server in a thread and return (thread, opened addresses) once a page was opened."""
        port = self.port
        opened, ready, result = [], Event(), []

        def show(url):
            opened.append(url)
            ready.set()

        def work():
            result.append(launch.main(["--data", str(self.folder), "--port", str(port)],
                                      tell=self.messages.append))
            ready.set()

        with patch.object(launch, "open_window", show):
            thread = Thread(target=work, daemon=True)
            thread.start()
            self.assertTrue(ready.wait(60))
        self.addCleanup(thread.join, 30)
        self.assertEqual(self.messages, [])
        return thread, opened, result

    def test_start_open_again_and_stop(self):
        thread, opened, result = self.start()
        url = f"http://127.0.0.1:{self.port}/table"
        self.assertEqual(opened, [url])
        for page in ("/", "/table"):
            self.assertIn("アプリを終了", self.request("GET", page)[1])
        self.assertEqual({path.name for path in self.folder.iterdir()} & {"planner.db", "backups"},
                         {"planner.db", "backups"})
        # A second click opens the page of the same server and ends.
        with patch.object(launch, "open_window", opened.append), patch.object(launch, "prepare") as prepare:
            self.assertEqual(launch.main(["--data", str(self.folder), "--port", str(self.port)]), 0)
            prepare.assert_not_called()
        self.assertEqual(opened, [url, url])
        # Another data folder is another application.
        other = self.folder.parent / "別のデータ"
        self.assertEqual(launch.main(["--data", str(other), "--port", str(self.port), "--no-browser"],
                                     tell=self.messages.append), 1)
        self.assertIn("ほかのアプリ", self.messages.pop())
        self.assertFalse((other / "planner.db").exists())

        self.assertEqual(self.stop(token="0" * 64)[0], 403)
        self.assertEqual(self.stop(token="")[0], 403)
        self.assertEqual(self.stop(origin="http://evil.invalid")[0], 403)
        self.assertEqual(self.request("GET", "/edit/stop")[0], 404)
        self.assertTrue(thread.is_alive())
        status, page = self.stop()
        self.assertEqual(status, 200)
        self.assertIn("終了しました", page)
        thread.join(15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result, [0])

    def test_ends_by_itself_after_the_last_window(self):
        with patch("planner.closing.CALM", 2), patch("planner.closing.ASKED", 3):
            thread = self.start()[0]
            self.assertIn("/static/alive.js", self.request("GET", "/table")[1])
            windows = [HTTPConnection("127.0.0.1", self.port, timeout=10) for _ in range(2)]
            for window in windows:
                window.request("GET", "/alive")
                self.assertEqual(window.getresponse().status, 200)
            thread.join(4)
            self.assertTrue(thread.is_alive())
            windows[0].sock.shutdown(socket.SHUT_RDWR)
            thread.join(4)
            self.assertTrue(thread.is_alive())
            windows[1].sock.shutdown(socket.SHUT_RDWR)
            thread.join(20)
            for window in windows:
                window.close()
            self.assertFalse(thread.is_alive())
        self.assertEqual(self.messages, [])

    def test_simultaneous_start_waits_for_the_first(self):
        key = launch.instance_key(self.make_folder())
        listener = launch.reserve(self.port)
        self.assertIsNone(launch.running(self.port, key))
        opened = []
        second = Thread(target=launch.launch, args=(self.folder,), daemon=True,
                        kwargs=dict(port=self.port, opened=opened.append))
        second.start()
        with listener:
            launch.prepare(self.folder / "planner.db")
            first = Thread(target=launch.serve, daemon=True, args=(
                self.folder / "planner.db", self.port, key, listener, opened.append))
            first.start()
            second.join(30)
            self.assertTrue(launch.wait_until_running(self.port, key))
            self.assertEqual(self.stop()[0], 200)
            first.join(15)
        self.assertEqual(set(opened), {f"http://127.0.0.1:{self.port}/table"})
        self.assertEqual(len(opened), 2)

    def make_folder(self):
        self.folder.mkdir(parents=True)
        return self.folder

    def test_public_port(self):
        self.assertEqual(launch.PORT, 8895)

    def test_other_program_on_the_port(self):
        class Other(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"0" * 64)

            def log_message(self, *args):
                pass

        with HTTPServer(("127.0.0.1", self.port), Other) as other:
            Thread(target=other.serve_forever, daemon=True).start()
            with patch.object(launch, "open_window") as opened:
                code = launch.main(["--data", str(self.folder), "--port", str(self.port)], tell=self.messages.append)
            other.shutdown()
        self.assertEqual(code, 1)
        opened.assert_not_called()
        self.assertIn("ほかのアプリ", self.messages[0])
        self.assertFalse((self.folder / "planner.db").exists())

    def test_an_answer_cut_off_by_the_end_is_not_another_program(self):
        with closing(socket.create_server(("127.0.0.1", self.port))) as server:
            def cut():
                client = server.accept()[0]
                client.recv(1000)
                client.close()
            thread = Thread(target=cut)
            thread.start()
            self.assertIsNone(launch.running(self.port, b"key"))
            thread.join()

    def test_failures_are_told_without_private_details(self):
        path = self.make_folder() / "planner.db"
        path.write_bytes(b"broken" * 1000)
        for change in (patch.object(launch, "prepare", side_effect=RuntimeError(f"{path} 12,345円")),
                       patch.object(launch, "prepare", launch.prepare)):
            with change:
                self.assertEqual(launch.main(["--data", str(self.folder), "--port", str(self.port), "--no-browser"],
                                             tell=self.messages.append), 1)
        self.assertEqual(launch.main(["--unknown"], tell=self.messages.append), 1)
        self.assertEqual(launch.main(["--data", str(ROOT / "data")], tell=self.messages.append), 1)
        self.assertEqual(path.read_bytes(), b"broken" * 1000)
        self.assertEqual(len(self.messages), 4)
        for message in self.messages:
            self.assertNotIn(str(self.folder), message)
            self.assertNotIn("12,345", message)
        self.assertIn("データを開けませんでした", self.messages[1])
        # A failed start must not keep the port.
        launch.reserve(self.port).close()

    def test_cut_off_key_is_made_again(self):
        path = self.make_folder() / "instance.key"
        path.write_bytes(b"short")
        self.assertEqual(launch.instance_key(self.folder), path.read_bytes())
        self.assertEqual(len(path.read_bytes()), 32)

    def test_windows_data_folder_holds_everything(self):
        with patch.object(db, "WINDOWS", True), patch.dict(os.environ, LOCALAPPDATA=str(self.folder.parent)):
            folder = db.data_directory()
            self.assertEqual(folder, self.folder.parent / "CashPlanner")
            launch.prepare(folder / "planner.db")
            with redirect_stdout(StringIO()):
                self.assertEqual(export.main(["--db", str(folder / "planner.db")]), 0)
        self.assertEqual(len(list((folder / "exports").glob("*.zip"))), 1)

    def open_window(self, command, *, exists=True, popen=None):
        """Open a page with this browser as the default one, without starting anything; return what was started."""
        values = {"ProgId": "架空HTML", "": command}
        registry = SimpleNamespace(HKEY_CURRENT_USER=1, HKEY_CLASSES_ROOT=2, OpenKey=MagicMock(),
                                   QueryValueEx=lambda key, name: (values[name], 1))
        if command is None:
            registry.OpenKey.side_effect = FileNotFoundError
        with (patch.object(launch, "WINDOWS", True), patch.dict(sys.modules, winreg=registry),
              patch.object(launch, "Path", PureWindowsFile), patch.object(PureWindowsFile, "exists", exists),
              patch.object(launch.subprocess, "Popen", side_effect=popen) as started,
              patch.object(launch.webbrowser, "open") as usual):
            launch.open_window("http://127.0.0.1:1/table")
        return [call.args[0] for call in started.call_args_list], [call.args[0] for call in usual.call_args_list]

    def test_a_window_of_its_own(self):
        url = "http://127.0.0.1:1/table"
        chrome = r"C:\Program Files\架空\chrome.exe"
        self.assertEqual(self.open_window(f'"{chrome}" --single-argument %1'), ([[chrome, "--new-window", url]], []))
        self.assertEqual(self.open_window(r"C:\架空\MSEDGE.EXE %1"), ([[r"C:\架空\MSEDGE.EXE", "--new-window", url]], []))
        # Whatever is unknown or fails: the page still opens, as before.
        self.assertEqual(self.open_window(r'"C:\架空\other.exe" %1'), ([], [url]))
        self.assertEqual(self.open_window("架空"), ([], [url]))
        self.assertEqual(self.open_window(None), ([], [url]))
        for value in (1, b"x"):  # Not a text at all.
            self.assertEqual(self.open_window(value), ([], [url]))
        self.assertEqual(self.open_window(f'"{chrome}"', exists=False), ([], [url]))
        self.assertEqual(self.open_window(f'"{chrome}"', popen=PermissionError), ([[chrome, "--new-window", url]], [url]))

    def test_windows_message_box(self):
        shown = []
        library = SimpleNamespace(windll=SimpleNamespace(user32=SimpleNamespace(
            MessageBoxW=lambda *args: shown.append(args))))
        with patch.object(launch, "WINDOWS", True), patch.dict(sys.modules, ctypes=library):
            launch.notify("架空の案内")
        self.assertEqual(shown, [(None, "架空の案内", "資金計画", 0x10010)])


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "資金 計画"
        self.root.mkdir()

    def run_setup(self, *, fail=None, ready=False, status=1):
        calls = []

        def run(command, **options):
            calls.append((list(map(str, command)), options))
            if fail is not None and fail in calls[-1][0]:
                raise subprocess.CalledProcessError(status, command)

        output = StringIO()
        with redirect_stdout(output), patch.object(setup_pc, "works", return_value=ready):
            code = setup_pc.main(self.root, run=run, desktop=self.root / "机")
        return code, calls, output.getvalue()

    def test_broken_environment_is_kept(self):
        folder = self.root / ".venv-cash-planner"
        folder.mkdir()
        marker = folder / "keep"
        marker.write_bytes(b"keep")
        code, calls, output = self.run_setup()
        self.assertEqual((code, calls, marker.read_bytes()), (1, [], b"keep"))
        self.assertIn("別の名前", output)

    def test_steps_and_second_run(self):
        code, calls, output = self.run_setup()
        self.assertEqual(code, 0)
        self.assertIn("準備ができました", output)
        venv, pip, shortcut = calls
        self.assertEqual(venv[0][1:], ["-m", "venv", str(self.root / ".venv-cash-planner")])
        self.assertEqual(pip[0][-2:], ["-r", str(self.root / "requirements-web.txt")])
        environment = shortcut[1]["env"]
        self.assertEqual(environment["PLANNER_ROOT"], str(self.root))
        self.assertEqual(environment["PLANNER_LINK"], "資金計画（公開版）.lnk")
        self.assertTrue(environment["PLANNER_PYTHON"].endswith("pythonw.exe"))
        # A second run keeps the working environment.
        self.assertEqual(len(self.run_setup(ready=True)[1]), 2)
        for step in ("venv", "pip", "powershell"):
            code, _, output = self.run_setup(fail=step)
            self.assertEqual(code, 1)
            self.assertIn("もう一度実行", output)
            self.assertNotIn(str(self.root), output)

    def test_another_shortcut_with_the_same_name_is_kept(self):
        code, _, output = self.run_setup(fail="powershell", status=3)
        self.assertEqual(code, 1)
        self.assertIn("上書きしていません", output)

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_shortcut_is_only_written_over_its_own(self):
        desktop = self.root / "机"
        desktop.mkdir()
        link = desktop / "架空.lnk"

        def make(script=setup_pc.SHORTCUT, folder=self.root):
            environment = os.environ | {"PLANNER_ROOT": str(folder), "PLANNER_PYTHON": sys.executable,
                                        "PLANNER_LINK": link.name, "PLANNER_DESKTOP": str(desktop)}
            return subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                                  capture_output=True, env=environment).returncode

        self.assertEqual((make(), make()), (0, 0))
        content = link.read_bytes()
        read = "(New-Object -ComObject WScript.Shell).CreateShortcut($env:PLANNER_TEST).IconLocation"
        icon = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                               "[Console]::OutputEncoding = [Text.Encoding]::UTF8; " + read],
                              capture_output=True, env=os.environ | {"PLANNER_TEST": str(link)}).stdout.decode()
        self.assertEqual(icon.strip(), str(self.root / "planner" / "static" / "icon.ico") + ",0")
        other = self.root / "別の写し"
        other.mkdir()
        self.assertEqual(make(folder=other), 3)  # Another copy of this application.
        self.assertEqual(link.read_bytes(), content)
        link.unlink()
        self.assertEqual(make(setup_pc.SHORTCUT.replace("$link.Arguments = '-B -m planner.launch'",
                                                        "$link.Arguments = 'other'")), 0)
        content = link.read_bytes()
        self.assertEqual(make(), 3)
        self.assertEqual(link.read_bytes(), content)

    def test_icon_has_every_size(self):
        icon = (ROOT / "planner" / "static" / "icon.ico").read_bytes()
        sizes = []
        for i in range(int.from_bytes(icon[4:6], "little")):
            entry = icon[6 + 16 * i:22 + 16 * i]
            size, at = int.from_bytes(entry[8:12], "little"), int.from_bytes(entry[12:16], "little")
            # Only the largest one may be a PNG: older readers fail on small ones.
            self.assertTrue(icon[at:].startswith(b"\x89PNG\r\n\x1a\n" if entry[0] == 0 else b"\x28\0\0\0"))
            self.assertLessEqual(at + size, len(icon))
            sizes.append(entry[0] or 256)
        self.assertEqual(icon[:4], b"\0\0\1\0")
        self.assertEqual(sizes, [16, 24, 32, 48, 256])

    def test_batch_file_is_ascii_with_windows_line_ends(self):
        content = (ROOT / "setup.cmd").read_bytes()
        content.decode("ascii")
        self.assertEqual(content.count(b"\n"), content.count(b"\r\n"))
        self.assertIn("Python 3.11以上", (ROOT / "docs" / "install-python.txt").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
