"""Prepare the application folder once. Uses only the standard library."""

import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
# Paths go through the environment, so spaces, quotes and Japanese need no escaping.
SHORTCUT = r"""
$ErrorActionPreference = 'Stop'
$desktop = $env:PLANNER_DESKTOP
if (-not $desktop) { $desktop = [Environment]::GetFolderPath('Desktop') }
$path = Join-Path $desktop $env:PLANNER_LINK
$link = (New-Object -ComObject WScript.Shell).CreateShortcut($path)
$own = $link.Arguments -eq '-B -m planner.launch' -and $link.TargetPath -eq $env:PLANNER_PYTHON -and
    $link.WorkingDirectory -eq $env:PLANNER_ROOT
if ((Test-Path -LiteralPath $path) -and -not $own) { exit 3 }
$link.TargetPath = $env:PLANNER_PYTHON
$link.Arguments = '-B -m planner.launch'
$link.WorkingDirectory = $env:PLANNER_ROOT
$link.IconLocation = (Join-Path $env:PLANNER_ROOT 'planner\static\icon.ico') + ',0'
$link.Save()
"""


def works(python):
    if not (python.parent.parent / "pyvenv.cfg").is_file() or not python.with_name("pythonw.exe").is_file():
        return False
    try:
        return subprocess.run([python, "-B", "-c", "import pip, sys; sys.exit(sys.prefix == sys.base_prefix)"], capture_output=True).returncode == 0
    except OSError:
        return False


def main(root=ROOT, *, run=subprocess.run, desktop=None):
    if sys.version_info < (3, 11):
        print("Python 3.11以上が必要です。")
        return 1
    environment = root / ".venv-cash-planner"
    desktop = desktop or os.environ.get("PLANNER_DESKTOP", "")
    scripts = environment / "Scripts"
    try:
        if not works(scripts / "python.exe"):
            if os.path.lexists(environment):
                print(".venv-cash-planner フォルダを別の名前にしてから、setup.cmd をもう一度実行してください。")
                return 1
            print("1/3 アプリ用の環境を作ります。")
            run([sys.executable, "-m", "venv", environment], check=True)
        print("2/3 必要な部品を入れます。インターネットを使います。")
        run([scripts / "python.exe", "-m", "pip", "install", "--disable-pip-version-check", "--quiet",
             "-r", root / "requirements-web.txt"], check=True)
        print("3/3 デスクトップにショートカットを作ります。")
        run(["powershell", "-NoProfile", "-NonInteractive", "-Command", SHORTCUT], check=True,
            env=os.environ | {"PLANNER_ROOT": str(root), "PLANNER_PYTHON": str(scripts / "pythonw.exe"),
                              "PLANNER_LINK": "資金計画（公開版）.lnk", "PLANNER_DESKTOP": str(desktop)})
    except (OSError, subprocess.CalledProcessError) as error:
        if getattr(error, "returncode", None) == 3 and "powershell" in error.cmd:
            print("デスクトップに、別の「資金計画（公開版）」のショートカットがあります。上書きしていません。")
            print("そのショートカットの名前を変えてから、setup.cmd をもう一度実行してください。")
            return 1
        print("準備を終えられませんでした。インターネットの接続を確認して、setup.cmd をもう一度実行してください。")
        return 1
    print("準備ができました。デスクトップの「資金計画（公開版）」から開いてください。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
