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


class DialogApi:
    """Native file dialogs for the page (window.pywebview.api.*). Only picks
    paths; the export/import itself runs through the server."""

    def choose_export_path(self):
        import webview
        import portable

        res = webview.windows[0].create_file_dialog(
            webview.FileDialog.SAVE, directory=str(Path.home() / "Documents"),
            save_filename=portable.default_filename(), file_types=("SpotiStats export (*.zip)",))
        path = (res[0] if isinstance(res, (list, tuple)) else res) if res else None
        if path and not str(path).lower().endswith(".zip"):
            path = f"{path}.zip"
        return path

    def choose_import_path(self):
        import webview

        res = webview.windows[0].create_file_dialog(
            webview.FileDialog.OPEN, directory=str(Path.home() / "Documents"),
            file_types=("SpotiStats export or Spotify history (*.zip;*.json)", "All files (*.*)"))
        return res[0] if res else None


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
