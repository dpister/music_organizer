"""The parts of the launcher you see: the app window (pywebview + Microsoft WebView2), the tray icon (pystray)
and Windows message boxes. The logic is in launcher.py; this file only talks to the GUI libraries."""
from __future__ import annotations

import ctypes
import json
import logging
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from music_organizer.config import local_dir

if TYPE_CHECKING:
    from music_organizer.launcher import Launcher

log = logging.getLogger("launcher")

HERE = Path(__file__).parent
ICON = HERE / "static" / "libsync.ico"
ICON_PNG = HERE / "static" / "libsync.png"
APP_ID = "LibSync.App"  # the taskbar groups and labels the window as LibSync, not as Python
APP_ID_KEY = r"Software\Classes\AppUserModelId\LibSync.App"
WEBVIEW2_CLIENT = r"SOFTWARE\{}Microsoft\EdgeUpdate\Clients\{{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}}"

LOADING = """<!doctype html><html><head><meta charset="utf-8"><style>
html, body { height: 100%; margin: 0; background: #0b0b0b; color: #a3a3a3; font: 15px system-ui, sans-serif; }
body { display: flex; align-items: center; justify-content: center; }
</style></head><body>Starting LibSync…</body></html>"""


def webview2_available() -> bool:
    """Is the WebView2 runtime installed? (Part of Windows 10/11; it stays when the Edge browser is removed.)"""
    if sys.platform != "win32":
        return True  # pywebview uses the system's own web view there
    import winreg  # noqa: PLC0415
    for root, wow in ((winreg.HKEY_LOCAL_MACHINE, "WOW6432Node\\"), (winreg.HKEY_LOCAL_MACHINE, ""),
                      (winreg.HKEY_CURRENT_USER, "")):
        try:
            with winreg.OpenKey(root, WEBVIEW2_CLIENT.format(wow)) as key:
                version, _ = winreg.QueryValueEx(key, "pv")
            if version and version != "0.0.0.0":
                return True
        except OSError:
            continue
    return False


def message(text: str) -> None:
    ctypes.windll.user32.MessageBoxW(None, text, "LibSync", 0x40)  # MB_ICONINFORMATION


def ask(text: str) -> bool:
    return ctypes.windll.user32.MessageBoxW(None, text, "LibSync", 0x4 | 0x10) == 6  # MB_YESNO|MB_ICONERROR → IDYES


def register_app() -> None:
    """This process is "LibSync" for Windows: the taskbar, and the name and icon on notifications. Windows reads the
    name and icon of an app id from the registry (without it a notification says "LibSync.App" and has no icon).
    Written at every start, so the icon path follows the folder. uninstall removes the key (plan, step 6)."""
    if sys.platform != "win32":
        return
    import winreg  # noqa: PLC0415
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, APP_ID_KEY) as key:
            winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, "LibSync")
            winreg.SetValueEx(key, "IconUri", 0, winreg.REG_SZ, str(ICON_PNG))
    except OSError:
        log.exception("Could not register LibSync's name for notifications")


class _PropVariant(ctypes.Structure):
    _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort), ("r2", ctypes.c_ushort), ("r3", ctypes.c_ushort),
                ("value", ctypes.c_wchar_p), ("pad", ctypes.c_void_p)]


class _Guid(ctypes.Structure):
    _fields_ = [("d1", ctypes.c_ulong), ("d2", ctypes.c_ushort), ("d3", ctypes.c_ushort), ("d4", ctypes.c_ubyte * 8)]

    def __init__(self, text: str):
        import uuid  # noqa: PLC0415
        u = uuid.UUID(text)
        super().__init__(u.time_low, u.time_mid, u.time_hi_version, (ctypes.c_ubyte * 8)(*u.bytes[8:]))


class _PropKey(ctypes.Structure):
    _fields_ = [("fmtid", _Guid), ("pid", ctypes.c_ulong)]


RELAUNCH_MAX = 255  # Windows refuses a longer System.AppUserModel.RelaunchCommand (E_INVALIDARG)


def relaunch_command() -> str:
    """What a pinned LibSync starts: this venv's pythonw.exe with the repo's LibSync.pyw, which goes to the repo
    folder first (the package isn't installed; the server it starts inherits that folder). No code in the
    command: a path with a quote in it (C:\\Dan's Folders) can't break it, and it stays short."""
    from music_organizer.install import PROJECT_ROOT, target  # noqa: PLC0415
    command = f'"{target()}" "{PROJECT_ROOT / "LibSync.pyw"}"'
    if len(command) > RELAUNCH_MAX:  # a very deep folder: Windows' short (8.3) names, where the drive has them
        command = f'"{_short_path(target())}" "{_short_path(PROJECT_ROOT / "LibSync.pyw")}"'
    return command


def _short_path(path: Path) -> str:
    buf = ctypes.create_unicode_buffer(1024)
    n = ctypes.windll.kernel32.GetShortPathNameW(str(path), buf, len(buf))
    return buf.value if 0 < n < len(buf) else str(path)


def set_relaunch(hwnd: int) -> None:
    """Pinning the window to the taskbar pins LibSync (its name, icon and start command), not pythonw.exe. Windows
    reads these from the window's property store (System.AppUserModel.ID and Relaunch*). Already pinned with the
    Python icon: unpin and pin again."""
    aumid = "{9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3}"  # PKEY_AppUserModel_*: 5 ID, 2 command, 3 icon, 4 name
    command = relaunch_command()
    if len(command) > RELAUNCH_MAX:
        raise OSError(f"The start command is {len(command)} characters, Windows takes {RELAUNCH_MAX}: "
                      f"move the LibSync folder to a shorter path. {command}")
    store = ctypes.c_void_p()
    hr = ctypes.windll.shell32.SHGetPropertyStoreForWindow(
        ctypes.c_void_p(hwnd), ctypes.byref(_Guid("{886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99}")), ctypes.byref(store))
    if hr != 0 or not store:
        raise OSError(f"SHGetPropertyStoreForWindow failed: {hr:#x}")
    vtable = ctypes.cast(ctypes.cast(store, ctypes.POINTER(ctypes.c_void_p)).contents.value,
                         ctypes.POINTER(ctypes.c_void_p))
    proto = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_PropKey), ctypes.POINTER(_PropVariant))
    set_value = proto(vtable[6])
    release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])
    try:
        for pid, value in ((5, APP_ID), (2, command), (3, f"{ICON},0"), (4, "LibSync")):
            hr = set_value(store, ctypes.byref(_PropKey(_Guid(aumid), pid)), ctypes.byref(_PropVariant(vt=31, value=value)))
            if hr != 0:
                raise OSError(f"IPropertyStore.SetValue({pid}) failed: {hr & 0xFFFFFFFF:#x}")
    finally:
        release(store)


NIIF_USER = 0x4  # the notification shows the tray icon (pystray sends none)
NIIF_NOSOUND = 0x10  # beep() is the sound, also where Windows holds notifications back (a game in full screen)


def notify(tray: Tray, text: str, title: str = "", silent: bool = False) -> None:
    """A Windows notification from the tray icon (silent: beep() is its sound). The header already says "LibSync" (register_app)."""
    try:
        from pystray._util import win32  # noqa: PLC0415
        tray.icon._message(win32.NIM_MODIFY, win32.NIF_INFO, szInfo=text[:255], szInfoTitle=title[:63],
                           dwInfoFlags=NIIF_USER | (NIIF_NOSOUND if silent else 0))
    except Exception:  # noqa: BLE001 - another platform, or pystray changed: its plain notification
        try:
            tray.icon.notify(text, title or "LibSync")
        except Exception:  # noqa: BLE001 - a notification is a nicety
            pass


def beep() -> None:
    """Windows' own "Exclamation" sound (as you set it; none if you turned it off)."""
    try:
        import winsound  # noqa: PLC0415
        winsound.PlaySound("SystemExclamation", winsound.SND_ALIAS | winsound.SND_ASYNC)
    except (ImportError, RuntimeError):  # not Windows, or no sound device
        pass


class _FlashInfo(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint), ("hwnd", ctypes.c_void_p), ("flags", ctypes.c_uint), ("count", ctypes.c_uint),
                ("timeout", ctypes.c_uint)]


def _fit(g: dict, screens: list) -> dict:
    """The saved window size and place, made to fit the screens there are now (a monitor may be gone).
    Without a saved size: 1400 × 900, at most 90 % of the main screen, centred."""
    main = screens[0] if screens else None
    max_w, max_h = (int(main.width * 0.9), int(main.height * 0.9)) if main else (1400, 900)
    out = dict(g)
    out["width"] = min(int(g.get("width") or 1400), max_w)
    out["height"] = min(int(g.get("height") or 900), max_h)
    x, y = g.get("x"), g.get("y")
    on_a_screen = x is not None and y is not None and any(
        s.x <= x + 100 <= s.x + s.width and s.y <= y + 20 <= s.y + s.height for s in screens)
    if not on_a_screen:
        out.pop("x", None)
        out.pop("y", None)  # centred
    return out


class _Api:
    """What the page in the window may call: window.pywebview.api.<name>()."""

    def __init__(self, launcher: Launcher):
        self._launcher = launcher

    def close_choice(self, choice: str) -> None:
        if choice in ("background", "stop"):
            self._launcher.close_choice(choice)

    def pick_folder(self, start: str = "") -> str:
        """Windows' folder dialog (Settings: Open another library / Move library; the welcome page)."""
        window = self._launcher.window
        return window.pick_folder(start) if window is not None else ""


class Window:
    """The app window. pywebview owns the main thread: run() blocks until the window is gone."""

    def __init__(self, launcher: Launcher):
        self.launcher = launcher
        self.w = None
        self._geometry_file = local_dir() / "window.json"

    def run(self) -> None:
        import webview  # noqa: PLC0415

        g = _fit(self._load_geometry(), webview.screens)
        self.w = webview.create_window(
            "LibSync", html=LOADING, js_api=_Api(self.launcher), width=g["width"],
            height=g["height"], x=g.get("x"), y=g.get("y"), min_size=(800, 500),
            maximized=g.get("maximized", False), background_color="#0b0b0b", text_select=True)
        self.w.events.closing += self._closing
        self.w.events.shown += self._set_icon
        webview.start(gui="edgechromium", private_mode=False, storage_path=str(local_dir() / "webview"))

    def _closing(self) -> bool:
        ok = self.launcher.on_close_requested()
        if ok:
            self._save_geometry()
        return ok

    def _set_icon(self) -> None:
        try:
            from System import Action  # noqa: PLC0415 - pythonnet, loaded by pywebview
            from System.Drawing import Icon  # noqa: PLC0415
            form = self.w.native
            form.Invoke(Action(lambda: setattr(form, "Icon", Icon(str(ICON)))))
        except Exception:  # noqa: BLE001 - the default icon is fine too
            log.exception("Could not set the window icon")
        try:  # its own import: a failed icon must not lose the pinning too
            from System import Action  # noqa: PLC0415
            form = self.w.native
            form.Invoke(Action(lambda: set_relaunch(int(form.Handle.ToInt64()))))
        except Exception:  # noqa: BLE001 - pinning then pins pythonw.exe
            log.exception("Could not set what a pinned LibSync starts")

    def _load_geometry(self) -> dict:
        try:
            return json.loads(self._geometry_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save_geometry(self) -> None:
        try:
            form = self.w.native
            maximized = str(form.WindowState) == "Maximized"
            g = self._load_geometry() if maximized else {}  # keep the normal size of a maximized window
            g.update(maximized=maximized)
            if not maximized and str(form.WindowState) != "Minimized":
                g.update(width=self.w.width, height=self.w.height, x=self.w.x, y=self.w.y)
            self._geometry_file.parent.mkdir(parents=True, exist_ok=True)
            self._geometry_file.write_text(json.dumps(g), encoding="utf-8")
        except Exception:  # noqa: BLE001 - next time it opens at the default size
            log.exception("Could not save the window size")

    def load(self, url: str) -> None:
        self.w.load_url(url)

    def show(self) -> None:
        self.w.show()
        self.w.restore()  # also when it was minimized
        try:  # to the front
            from System import Action  # noqa: PLC0415
            form = self.w.native
            form.Invoke(Action(form.Activate))
        except Exception:  # noqa: BLE001
            pass

    def _hwnd(self) -> int:
        return int(self.w.native.Handle.ToInt64())

    def in_front(self) -> bool:
        """You are working in the window (it isn't minimized, hidden or behind another one)."""
        try:
            user32 = ctypes.windll.user32
            user32.GetForegroundWindow.restype = ctypes.c_void_p
            return user32.GetForegroundWindow() == self._hwnd()
        except Exception:  # noqa: BLE001 - then you are told
            return False

    def flash(self) -> None:
        """The taskbar button flashes until you open the window."""
        try:
            info = _FlashInfo(ctypes.sizeof(_FlashInfo), self._hwnd(), 0x3 | 0xC, 0, 0)  # FLASHW_ALL | FLASHW_TIMERNOFG
            ctypes.windll.user32.FlashWindowEx(ctypes.byref(info))
        except Exception:  # noqa: BLE001 - there is the notification
            log.exception("Could not flash the taskbar button")

    def hide(self) -> None:
        self.w.hide()

    def destroy(self) -> None:
        if self.w is not None:
            self.w.destroy()

    def ask_in_page(self, text: str) -> bool:
        """Show "Close LibSync?" in the page (base.html). False if the page can't (e.g. still loading)."""
        try:
            return self.w.evaluate_js(f"window.libsyncAskClose ? window.libsyncAskClose({json.dumps(text)}) : false") is True
        except Exception:  # noqa: BLE001
            return False

    def confirm(self, text: str) -> bool:
        return bool(self.w.create_confirmation_dialog("LibSync", text))

    def pick_folder(self, start: str = "") -> str:
        import webview  # noqa: PLC0415
        start_dir = start if start and Path(start).is_dir() else str(Path(start).parent) if start else ""
        chosen = self.w.create_file_dialog(webview.FileDialog.FOLDER, directory=start_dir)
        return chosen[0] if chosen else ""


class Tray:
    """The icon by the clock. Shown only while LibSync runs without a window (see launcher.py)."""

    def __init__(self, launcher: Launcher):
        import pystray  # noqa: PLC0415
        from PIL import Image  # noqa: PLC0415

        register_app()  # before the first window or icon: they are LibSync's, not Python's
        self.icon = pystray.Icon("LibSync", Image.open(ICON), "LibSync", menu=pystray.Menu(
            pystray.MenuItem("Open LibSync", lambda _icon, _item: launcher.open_window(), default=True),
            pystray.MenuItem("Quit LibSync", lambda _icon, _item: launcher.request_quit()),
        ))
        self._open_on_click(launcher)
        self.icon.run_detached(setup=lambda _icon: None)  # not shown yet
        self._stopped = False

    def _open_on_click(self, launcher: Launcher) -> None:
        """A click on a notification opens LibSync (pystray only knows clicks on the icon)."""
        try:
            from pystray._util import win32  # noqa: PLC0415
            handlers = self.icon._message_handlers
            before = handlers[win32.WM_NOTIFY]

            def on_notify(wparam, lparam):
                if lparam == win32.WM_USER + 5:  # NIN_BALLOONUSERCLICK
                    return launcher.open_window()
                return before(wparam, lparam)
            handlers[win32.WM_NOTIFY] = on_notify
        except Exception:  # noqa: BLE001 - another platform, or pystray changed: only the icon opens it
            log.warning("A click on a notification won't open LibSync", exc_info=True)

    @property
    def visible(self) -> bool:
        return bool(self.icon.visible)

    def show(self, title: str) -> None:
        self.icon.title = title
        self.icon.visible = True

    def hide(self) -> None:
        self.icon.visible = False

    def set_title(self, title: str) -> None:
        if self.icon.title != title:
            self.icon.title = title

    def stop(self) -> None:
        if not self._stopped:
            self._stopped = True
            try:
                self.icon.visible = False
                self.icon.stop()
            except Exception:  # noqa: BLE001
                pass
