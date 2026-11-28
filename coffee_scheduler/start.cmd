@echo off
setlocal
cd /d "%~dp0"
set "check=import sys, sqlite3, ssl; sys.exit(sys.version_info[:2] < (3, 10))"
py -3 -c "%check%" >nul 2>&1
if not errorlevel 1 goto launcher
python -c "%check%" >nul 2>&1
if not errorlevel 1 goto python
for /d %%V in ("%ProgramFiles(x86)%\WXWork\*") do (
  if exist "%%~fV\WeComAgent\python\3.10\python.exe" (
    "%%~fV\WeComAgent\python\3.10\python.exe" -c "%check%" >nul 2>&1
    if not errorlevel 1 (
      set "coffee_python=%%~fV\WeComAgent\python\3.10\python.exe"
      goto bundled
    )
  )
)
echo Python 3.10 or newer with SQLite is required. See README.md.
pause
exit /b 1

:launcher
py -3 app.py %*
goto finish
:python
python app.py %*
goto finish
:bundled
"%coffee_python%" app.py %*
:finish
if errorlevel 1 pause
