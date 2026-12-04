"""SpotiStats app: on launch, look up tags for new songs, then show the stats.

    pythonw app.py            open in its own window (pywebview)
    python  app.py --browser  open in the default browser instead
    python  app.py --no-lookup  skip the tag lookup on launch
"""
import ctypes
import logging
import sys
import time
import webbrowser
from pathlib import Path

import db
import enrich
import server

ICON = Path(__file__).parent / "static" / "icon.ico"


def main():
    db.ensure_dirs()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(message)s",
        handlers=[logging.FileHandler(db.DATA_DIR / "app.log", encoding="utf-8")],
    )
    conn = db.connect()
    db.init_schema(conn)
    conn.close()

    cfg = db.load_config()
    srv = server.start(cfg["port"])
    url = f"http://127.0.0.1:{srv.server_address[1]}/"

    if "--no-lookup" not in sys.argv:
        enrich.start_background()

    if "--browser" not in sys.argv:
        try:
            import webview

            # Own taskbar identity, so Windows shows our icon instead of Python's.
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("SpotiStats.App")
            webview.create_window("SpotiStats", url, width=1240, height=860, min_size=(820, 560))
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
