"""Start the planner for one person: one process, one data folder, one click."""

import argparse
from http.client import HTTPConnection, HTTPException
import hmac
import os
from pathlib import Path
import re
from secrets import token_bytes, token_hex
import socket
import subprocess
import sys
from threading import Thread
from time import monotonic, sleep
import webbrowser

from .compat import WINDOWS, private_file
from .db import DatabaseError, _database_path, _make_parents, data_directory, open_database

TITLE = "資金計画"
PORT = 8895
START_SECONDS = 60
NEW_WINDOW = {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "vivaldi.exe"}
NEXT = "PCを再起動してからもう一度開いてください。直らないときは「使い方」の「起動しないとき」を見てください。"


class LaunchError(Exception):
    """A message that is safe to show, without names, amounts or paths."""


def notify(message):
    if WINDOWS:
        import ctypes

        # MB_ICONERROR | MB_SETFOREGROUND
        ctypes.windll.user32.MessageBoxW(None, message, TITLE, 0x10010)
    else:
        print(message, file=sys.stderr)


def default_browser():
    """Return the program that opens web pages on this PC if it is known to take --new-window, else None."""
    import winreg

    choice = r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\http\UserChoice"
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, choice) as key:
        name = winreg.QueryValueEx(key, "ProgId")[0]
    with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, name + r"\shell\open\command") as key:
        command = winreg.QueryValueEx(key, "")[0]
    found = re.match(r'"([^"]+\.exe)"|(\S+\.exe)', command, re.IGNORECASE)
    path = Path(found[1] or found[2]) if found else None
    return path if path and path.name.lower() in NEW_WINDOW and path.is_file() else None


def open_window(url):
    """Open the page in a window of its own, not as one more tab; if that cannot be done, open it anyway."""
    if WINDOWS:
        try:
            browser = default_browser()
            if browser:
                subprocess.Popen([str(browser), "--new-window", url], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return
        except Exception:  # Whatever the settings of the PC hold, the page must open.
            pass
    webbrowser.open(url)


def instance_key(folder):
    """Return the secret of this data folder, creating it on the first start."""
    path = folder / "instance.key"
    try:
        with open(path, "xb") as file:
            private_file(file.fileno())
            file.write(token_bytes(32))
    except FileExistsError:
        pass
    key = path.read_bytes()
    if len(key) != 32:
        path.unlink()  # A write that was cut off; nothing else depends on the value.
        return instance_key(folder)
    return key


def running(port, key):
    """True for this planner, False for another program, None while nobody answers."""
    nonce = token_hex(16)
    connection = HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        connection.request("GET", "/instance/" + nonce)
        response = connection.getresponse()
        if response.status == 503:
            return None  # It is about to end and will leave the port.
        answer = response.read(65)
    except ConnectionError:
        return None
    except HTTPException:
        return False
    except OSError:
        return None
    finally:
        connection.close()
    return hmac.compare_digest(answer, hmac.digest(key, nonce.encode(), "sha256").hex().encode())


def reserve(port):
    """Listen before touching any data, so that only one process can go on."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if WINDOWS:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
        listener.listen()  # Linux lets two processes bind until one of them listens.
    except OSError:
        listener.close()
        return None
    return listener


def wait_until_running(port, key, seconds=START_SECONDS, alive=lambda: True):
    deadline = monotonic() + seconds
    while alive() and monotonic() < deadline:
        answer = running(port, key)
        if answer is not None:
            return answer
        sleep(.2)
    return None


def prepare(db):
    with open_database(db):
        pass


def serve(db, port, key, listener, opened):
    import uvicorn

    from .web import create_app

    server = None

    def stop():
        server.should_exit = True

    app = create_app(db, port=port, instance_key=key, stop=stop)
    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=port, proxy_headers=False, access_log=False, ws="none",
        log_config=None, log_level="critical", timeout_graceful_shutdown=5,
    ))
    finished = False

    def open_when_ready():
        if wait_until_running(port, key, alive=lambda: not finished):
            opened(f"http://127.0.0.1:{port}/table")

    waiting = Thread(target=open_when_ready, daemon=True)
    waiting.start()
    try:
        server.run(sockets=[listener])
    finally:
        finished = True
    if not server.started:
        raise LaunchError("画面を用意できませんでした。" + NEXT)


def launch(folder, *, port=PORT, opened=None):
    opened = opened or open_window
    folder = _database_path(folder)
    _make_parents(folder)
    key = instance_key(folder)
    deadline = monotonic() + START_SECONDS
    # Another start may still be preparing the data, or the application may just be ending: ask until one is true.
    while (listener := reserve(port)) is None and (answer := running(port, key)) is None and monotonic() < deadline:
        sleep(.2)
    if listener is None:
        if not answer:
            raise LaunchError(
                f"ほかのアプリが、このアプリの使う番号（ポート{port}）を使っているため、開けませんでした。"
                "ほかのアプリを終了するか、PCを再起動してから、もう一度開いてください。")
        opened(f"http://127.0.0.1:{port}/table")
        return
    with listener:
        try:
            prepare(folder / "planner.db")
        except DatabaseError as error:
            raise LaunchError(f"データを開けませんでした。{error}\nデータは変えていません。"
                              "「使い方」の「起動しないとき」を見てください。") from None
        serve(folder / "planner.db", port, key, listener, opened)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise LaunchError("起動の指定が正しくありません。setup.cmd をもう一度実行してください。")


def main(argv=None, *, tell=notify):
    try:
        parser = _Parser(description="資金計画を開く")
        parser.add_argument("--data", type=Path, default=None, metavar="FOLDER")
        parser.add_argument("--port", type=int, default=PORT)
        parser.add_argument("--no-browser", action="store_true")
        args = parser.parse_args(argv)
        launch(args.data or data_directory().expanduser(), port=args.port,
               opened=(lambda url: None) if args.no_browser else open_window)
    except LaunchError as error:
        tell(str(error))
        return 1
    except (Exception, SystemExit):
        # The text of an unexpected error may contain paths or values.
        tell("起動できませんでした。" + NEXT)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
