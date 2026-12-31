@echo off
rem Run once. Keep this file ASCII: cmd reads it in the code page of the PC.
setlocal DisableDelayedExpansion
cd /d "%~dp0"
rem The Python launcher must not download Python by itself.
set "PYTHON_MANAGER_AUTOMATIC_INSTALL=false"
set "CHECK=import sys; sys.exit(sys.version_info < (3, 11))"
set "PY="
py -3 -c "%CHECK%" >nul 2>nul && set "PY=py -3"
if not defined PY python -c "%CHECK%" >nul 2>nul && set "PY=python"
if not defined PY goto nopython
%PY% -B -m planner.setup_pc
set "RESULT=%ERRORLEVEL%"
goto done
:nopython
powershell -NoProfile -NonInteractive -Command "Get-Content -Encoding UTF8 -LiteralPath docs\install-python.txt"
set "RESULT=1"
:done
if not defined PLANNER_NO_PAUSE pause
exit /b %RESULT%
