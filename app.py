"""SpotiStats app. The window opens at once (where it was last time) on a loading
screen; behind it the page turns the genre answers songCollector saved into
genres (no network, well under a second), draws the stats, and fades in.

    pythonw app.py            open in its own window (pywebview)
    python  app.py --browser  open in the default browser instead
"""
import ctypes
import logging
import logging.handlers
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

import db
import enrich
import server
import winplace

ICON = Path(__file__).parent / "static" / "icon.ico"


BUSY = {"ok": False, "error": "another export/import is running"}
COLLECTOR_MUTEX = "Local\\SpotiStatsSongCollector"  # songCollector holds it while it runs


def theme_background():
    """The app's background for the Windows theme (style.css --bg), so the window
    shows that colour from its first moment instead of white."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            light = winreg.QueryValueEx(k, "AppsUseLightTheme")[0]
    except OSError:
        light = 1
    return "#faf9f5" if light else "#262624"


def ensure_collector():
    """Start songCollector if it isn't running (say it was closed or crashed),
    so opening the app always brings recording back. Installed builds only."""
    if not getattr(sys, "frozen", False):
        return
    exe = Path(sys.executable).parent.parent / "songCollector" / "songCollector.exe"
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenMutexW.restype = ctypes.c_void_p
    h = k32.OpenMutexW(0x00100000, False, COLLECTOR_MUTEX)  # SYNCHRONIZE
    if h:
        k32.CloseHandle(ctypes.c_void_p(h))
        return
    if exe.is_file():
        logging.getLogger("app").info("songCollector wasn't running; starting it")
        subprocess.Popen([str(exe)], cwd=str(exe.parent), close_fds=True,
                         creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)


class DialogApi:
    """Export/import for the app window (window.pywebview.api.*). The file is
    always picked in a native dialog here and never comes from a web request,
    so no website can make the app read or write a file of its choosing.
    Returns {"ok": True} once the job started, or None if the dialog was
    cancelled; progress is polled from /api/status."""

    def export_data(self):
        import webview
        import portable

        res = webview.windows[0].create_file_dialog(
            webview.FileDialog.SAVE, directory=str(Path.home() / "Documents"),
            save_filename=portable.default_filename(), file_types=("SpotiStats export (*.zip)",))
        path = (res[0] if isinstance(res, (list, tuple)) else res) if res else None
        if not path:
            return None
        if not str(path).lower().endswith(".zip"):
            path = f"{path}.zip"
        return {"ok": True} if portable.start_job("export", portable.export_archive, path) else BUSY

    def import_data(self):
        import webview
        import portable

        res = webview.windows[0].create_file_dialog(
            webview.FileDialog.OPEN, directory=str(Path.home() / "Documents"),
            file_types=("SpotiStats export or Spotify history (*.zip;*.json)", "All files (*.*)"))
        if not res:
            return None
        return {"ok": True} if portable.start_job("import", portable.import_file, res[0]) else BUSY


def main():
    db.ensure_dirs()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(message)s",
        handlers=[logging.handlers.RotatingFileHandler(
            db.DATA_DIR / "app.log", maxBytes=512_000, backupCount=1, encoding="utf-8")],
    )
    conn = db.connect()
    db.init_schema(conn)
    conn.close()

    try:
        ensure_collector()
    except Exception:  # never keep the app from opening
        logging.getLogger("app").exception("couldn't check on songCollector")

    cfg = db.load_config()
    srv = server.start(cfg["port"])
    url = f"http://127.0.0.1:{srv.server_address[1]}/"

    if "--browser" not in sys.argv:
        try:
            import webview

            # Own taskbar identity, so Windows shows our icon instead of Python's.
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("SpotiStats.App")
            place = winplace.load()  # where it was last time (None: first launch, or that screen is gone)
            win = webview.create_window(
                "SpotiStats", url, width=1240, height=860, min_size=(820, 560),
                maximized=place["maximized"] if place else True,
                x=0 if place else None, y=0 if place else None,  # a fixed start; the saved place goes on below
                background_color=theme_background(), js_api=DialogApi())
            # The page shows a loading screen and turns saved genre answers into genres itself.

            def before_show(window):
                if place:
                    winplace.apply(window.native.Handle.ToInt64(), place)

            def closing(window):
                try:
                    winplace.save(window.native.Handle.ToInt64())
                except Exception:
                    logging.getLogger("app").exception("couldn't save the window's place")

            win.events.before_show += before_show
            win.events.closing += closing
            # Edge's own data (its compiled GPU shaders, the page's remembered view) in a folder
            # that is kept: in private mode it was thrown away on every exit, so each launch
            # recompiled the shaders, freezing the first visit to a page for ~85-100 ms.
            webview.start(icon=str(ICON), private_mode=False, storage_path=str(db.DATA_DIR / "webview"))
            srv.shutdown()
            return
        except Exception:
            logging.exception("window failed; falling back to the browser")

    try:  # the browser fallback has no loading screen: finish genres first
        enrich.process_fetched()
    except Exception:
        logging.getLogger("app").exception("processing genre answers failed")
    webbrowser.open(url)
    print(f"SpotiStats running at {url} (Ctrl+C to quit)")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        srv.shutdown()


if __name__ == "__main__":
    main()
