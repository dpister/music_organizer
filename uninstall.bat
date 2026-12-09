@echo off
rem Remove LibSync from this computer: its shortcuts, its notification entry in the registry and
rem %LOCALAPPDATA%\LibSync (this computer's settings, logs, window storage, unfinished downloads).
rem Your library and its .libsync folder (songs, database, covers, backups) are never touched.
setlocal
cd /d "%~dp0"
echo This removes LibSync from this computer: its shortcuts, its settings on this computer and its logs.
echo Your library (songs, database, covers) stays where it is.
echo If LibSync is running it is closed first.
echo.
choice /c YN /m "Remove LibSync from this computer"
if errorlevel 2 goto end
if not exist .venv\Scripts\python.exe (
  echo.
  echo The Python environment ^(.venv^) is missing. Run setup.bat first, or delete these by hand:
  echo   the LibSync shortcuts on the desktop and in the Start menu, and %LOCALAPPDATA%\LibSync
  goto done
)
echo.
.venv\Scripts\python.exe -m music_organizer.install --uninstall
:done
echo.
pause
:end
endlocal
