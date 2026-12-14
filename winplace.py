"""Remembers where the app window was: its normal size and place, whether it was
maximized, and so which screen it was on. Uses Windows' own window placement
(GetWindowPlacement / SetWindowPlacement), which keeps the restored size of a
maximized window and works across screens with different scaling.

Saved in window.json next to the data when the window closes; put back just
before the window first shows. A place that is no longer on any screen (say a
monitor was unplugged) is ignored, and the window opens maximized as before.
"""
import ctypes
import ctypes.wintypes as wt
import json
import logging
import os

import db

PATH = db.DATA_DIR / "window.json"
SW_SHOWNORMAL, SW_SHOWMINIMIZED, SW_SHOWMAXIMIZED = 1, 2, 3
WPF_RESTORETOMAXIMIZED = 2
MONITOR_DEFAULTTONULL = 0

log = logging.getLogger("app")


class WINDOWPLACEMENT(ctypes.Structure):
    _fields_ = [("length", wt.UINT), ("flags", wt.UINT), ("showCmd", wt.UINT),
                ("ptMinPosition", wt.POINT), ("ptMaxPosition", wt.POINT), ("rcNormalPosition", wt.RECT)]


_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.GetWindowPlacement.argtypes = [wt.HWND, ctypes.POINTER(WINDOWPLACEMENT)]
_user32.SetWindowPlacement.argtypes = [wt.HWND, ctypes.POINTER(WINDOWPLACEMENT)]
_user32.MonitorFromRect.argtypes = [ctypes.POINTER(wt.RECT), wt.DWORD]
_user32.MonitorFromRect.restype = wt.HMONITOR


def load():
    """The saved placement ({left, top, right, bottom, maximized}), or None if there
    is none or it would be off every screen."""
    try:
        p = json.loads(PATH.read_text(encoding="utf-8"))
        left, top, right, bottom = (int(p[k]) for k in ("left", "top", "right", "bottom"))
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if right - left < 200 or bottom - top < 150:
        return None
    # The title bar must be on a screen, or the window couldn't be dragged back.
    bar = wt.RECT(left + 40, top, right - 40, top + 30)
    if not _user32.MonitorFromRect(ctypes.byref(bar), MONITOR_DEFAULTTONULL):
        return None
    return {"left": left, "top": top, "right": right, "bottom": bottom, "maximized": bool(p.get("maximized"))}


def apply(hwnd, p):
    """Put the window at the saved normal place, just before it shows. A maximized
    window is shown maximized right here, on the screen its normal place is on
    (setting only the place would undo the maximized state)."""
    wp = WINDOWPLACEMENT()
    wp.length = ctypes.sizeof(WINDOWPLACEMENT)
    wp.showCmd = SW_SHOWMAXIMIZED if p["maximized"] else 0  # 0 (SW_HIDE): only the place; it shows next
    wp.rcNormalPosition = wt.RECT(p["left"], p["top"], p["right"], p["bottom"])
    if not _user32.SetWindowPlacement(hwnd, ctypes.byref(wp)):
        log.warning("couldn't restore the window's place (error %s)", ctypes.get_last_error())


def save(hwnd):
    """Save where the window is now (its normal place, and whether it's maximized)."""
    wp = WINDOWPLACEMENT()
    wp.length = ctypes.sizeof(WINDOWPLACEMENT)
    if not _user32.GetWindowPlacement(hwnd, ctypes.byref(wp)):
        return
    r = wp.rcNormalPosition
    maximized = wp.showCmd == SW_SHOWMAXIMIZED or (
        wp.showCmd == SW_SHOWMINIMIZED and wp.flags & WPF_RESTORETOMAXIMIZED)  # closed from the taskbar
    data = {"left": r.left, "top": r.top, "right": r.right, "bottom": r.bottom, "maximized": bool(maximized)}
    tmp = PATH.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, PATH)
    except OSError:
        log.exception("couldn't save the window's place")
