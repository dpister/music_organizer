"""What a LibSync pinned to the taskbar starts: `pythonw.exe "<repo>\\LibSync.pyw"` (desktop.relaunch_command).

Windows keeps that command (at most 255 characters) without a working folder: this file goes to the repo folder,
so `python -m music_organizer.server`, which the launcher starts, finds the package."""
import os
import runpy
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)
runpy.run_module("music_organizer", run_name="__main__", alter_sys=True)
