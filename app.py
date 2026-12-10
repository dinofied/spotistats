"""SpotiStats app: on launch, turn the genre answers songCollector saved into
genres (no network, well under a second), then show the stats.

    pythonw app.py            open in its own window (pywebview)
    python  app.py --browser  open in the default browser instead
"""
import ctypes
import logging
import logging.handlers
import sys
import time
import webbrowser
from pathlib import Path

import db
import enrich
import server

ICON = Path(__file__).parent / "static" / "icon.ico"


BUSY = {"ok": False, "error": "another export/import is running"}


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

    cfg = db.load_config()
    srv = server.start(cfg["port"])
    url = f"http://127.0.0.1:{srv.server_address[1]}/"

    try:
        enrich.process_fetched()
    except Exception:  # never keep the app from opening
        logging.getLogger("app").exception("processing genre answers failed")

    if "--browser" not in sys.argv:
        try:
            import webview

            # Own taskbar identity, so Windows shows our icon instead of Python's.
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("SpotiStats.App")
            webview.create_window("SpotiStats", url, width=1240, height=860, min_size=(820, 560),
                                  js_api=DialogApi())
            webview.start(icon=str(ICON))
            srv.shutdown()
            return
        except Exception:
            logging.exception("window failed; falling back to the browser")

    webbrowser.open(url)
    print(f"SpotiStats running at {url} (Ctrl+C to quit)")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        srv.shutdown()


if __name__ == "__main__":
    main()
