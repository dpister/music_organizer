@echo off
rem LibSync setup: run once after downloading LibSync, and again after moving its folder (safe to run any time).
rem Makes the Python environment (.venv), installs the packages and creates the shortcuts.
setlocal
cd /d "%~dp0"
echo LibSync setup
echo.

rem A .venv whose Python is gone (Python removed or updated) is made again.
if exist .venv\Scripts\python.exe (
  .venv\Scripts\python.exe -c "import sys" >nul 2>&1
  if errorlevel 1 (
    echo The Python environment in .venv doesn't work any more: making it again.
    rmdir /s /q .venv
  )
)
if not exist .venv\Scripts\python.exe (
  echo Making the Python environment ^(.venv^)...
  py -3.14 -m venv .venv >nul 2>&1
  if not exist .venv\Scripts\python.exe python -m venv .venv
  if not exist .venv\Scripts\python.exe goto nopython
)

echo Installing the packages LibSync needs ^(a minute the first time^)...
.venv\Scripts\python.exe -m pip install --disable-pip-version-check -q -U -r requirements.txt
if errorlevel 1 goto failed

echo Creating the shortcuts...
.venv\Scripts\python.exe -m music_organizer.install
if errorlevel 1 goto failed

goto end

:nopython
echo.
echo Python 3.14 was not found. Install it from https://www.python.org/downloads/
echo ^(tick "Add python.exe to PATH"^), then run setup.bat again.
pause
exit /b 1

:failed
echo.
echo Setup failed: see the messages above. Running setup.bat again is safe.
pause
exit /b 1

:end
endlocal
