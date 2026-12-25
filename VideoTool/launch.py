# -*- coding: utf-8 -*-
"""Starter used by the desktop shortcut.

Reuse a matching local service. Upgrade an idle older instance in place.
Otherwise start the service (which opens Edge app mode by default).
"""
import json
import sys
import time
import traceback
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))


def _running_version(session, base):
    import requests
    try:
        resp = session.get(base + "/api/ping", timeout=1.2, allow_redirects=False)
        data = resp.json() if resp.status_code == 200 else {}
        if data.get("app") == "video-downloader":
            return data.get("version")
    except (requests.RequestException, ValueError):
        pass
    return None


def _restart_idle(session, base, token):
    import requests
    try:
        # The service refuses shutdown while downloading or waiting for login.
        resp = session.post(base + "/api/shutdown", json={}, timeout=3,
                            headers={"X-Tool-Token": token}, allow_redirects=False)
        if resp.status_code != 200 or not resp.json().get("ok"):
            return False
        for _ in range(30):
            time.sleep(0.1)
            if _running_version(session, base) is None:
                return True
    except (requests.RequestException, ValueError):
        pass
    return False


def main():
    import requests
    from server import APP_VERSION, RUNTIME_PATH, TOKEN, open_ui, serve, setup_logging

    setup_logging()
    no_browser = "--no-browser" in sys.argv
    try:
        info = json.loads(RUNTIME_PATH.read_text(encoding="utf-8"))
        port = int(info.get("port") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        port = 0
    if 0 < port <= 65535:
        base = "http://127.0.0.1:%d" % port
        with requests.Session() as session:
            session.trust_env = False
            version = _running_version(session, base)
            if version:
                if (version != APP_VERSION and version == info.get("version")
                        and _restart_idle(session, base, TOKEN)):
                    serve(no_browser=no_browser, preferred_port=port)
                    return
                if not no_browser:
                    open_ui(port)
                return
    serve(no_browser=no_browser)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        try:
            data_dir = BASE_DIR / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            (data_dir / "launch-error.log").write_text(
                time.strftime("%Y-%m-%d %H:%M:%S\n") + traceback.format_exc(),
                encoding="utf-8",
            )
        except Exception:
            pass
        raise
