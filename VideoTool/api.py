# -*- coding: utf-8 -*-
"""接口层：本地 HTTP 服务、路由分发、文件夹选择与启动入口。"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from assets import (
    MAX_IMAGE_BYTES, WALLPAPER_PATH, WALL_LOCK, register_assets, save_asset,
    store_wallpaper
)
from core import (
    APP_NAME, APP_VERSION, ASSETS_DIR, COOKIE_CHOICES, CREATE_NO_WINDOW, DATA_DIR,
    FFMPEG, QUALITY_CHOICES, RUNTIME_PATH, TASKS, TOKEN, WEB_DIR, YTDLP, _clean_text,
    _decode, _desktop_dir, load_config, logger, save_config, setup_logging, tool_env,
    valid_cover_dir
)
from platforms.generic import YouTubeVerification, youtube_preview
from platforms.sph import sph_save_cookie
from platforms.sph_login import (
    _sph_set_login, sph_login_snapshot, sph_logout, start_sph_login
)
from tasks import (
    build_info, cancel_task, create_task, has_active_tasks
)


PICK_LOCK = threading.Lock()


LAST_ACTIVITY = time.time()


httpd_ref = None


def _write_runtime():
    data = {
        "port": httpd_ref.server_address[1] if httpd_ref else 0,
        "pid": os.getpid(),
        "started": time.time(),
        "version": APP_VERSION,
    }
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = RUNTIME_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(str(tmp), str(RUNTIME_PATH))


def _remove_runtime():
    try:
        if RUNTIME_PATH.exists():
            data = json.loads(RUNTIME_PATH.read_text(encoding="utf-8"))
            if int(data.get("pid") or 0) == os.getpid():
                RUNTIME_PATH.unlink()
    except Exception:
        pass


def open_folder(path_value):
    raw = str(path_value or "").strip().strip('"')
    path = Path(os.path.expandvars(os.path.expanduser(raw)))
    if not path.is_absolute():
        raise ValueError("目录必须是绝对路径")
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        os.startfile(str(path))
    else:
        subprocess.Popen(["xdg-open", str(path)])


def pick_folder(initial, kind="video"):
    with PICK_LOCK:
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            try:
                root.withdraw()
                try:
                    root.wm_attributes("-topmost", True)
                except Exception:
                    pass
                start = initial if os.path.isdir(initial) else str(_desktop_dir())
                result = filedialog.askdirectory(
                    parent=root, initialdir=start, mustexist=False,
                    title="选择封面保存文件夹" if kind == "cover" else "选择视频保存文件夹",
                )
                return os.path.normpath(result) if result else ""
            finally:
                root.destroy()
        except Exception as exc:
            raise RuntimeError("无法打开文件夹选择窗口：%s" % exc)


class Handler(BaseHTTPRequestHandler):
    server_version = "VideoDownloader/" + APP_VERSION

    def log_message(self, fmt, *args):
        line = fmt % args
        if "/api/task/" in line and "/cancel" not in line:
            return
        logger.info("%s %s", self.address_string(), line)

    def _update_activity(self):
        global LAST_ACTIVITY
        LAST_ACTIVITY = time.time()

    def _send_bytes(self, data, content_type, status=200):
        if isinstance(data, str):
            data = data.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass

    def _json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send_bytes(body, "application/json; charset=utf-8", status)

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except Exception:
            length = 0
        if length > 2_000_000:
            raise ValueError("请求内容过大")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception:
            raise ValueError("请求格式错误")
        if not isinstance(obj, dict):
            raise ValueError("请求格式错误")
        return obj

    def _auth(self):
        if self.headers.get("X-Tool-Token") != TOKEN:
            self._json({"ok": False, "error": "未授权：请从桌面快捷方式重新打开工具"}, 403)
            return False
        return True

    def _serve_asset(self, path):
        if path == "/favicon.ico":
            target = ASSETS_DIR / "icon.ico"
        else:
            rel = unquote(path[len("/assets/"):])
            target = (ASSETS_DIR / rel).resolve()
            root = ASSETS_DIR.resolve()
            if target != root and root not in target.parents:
                self.send_error(404)
                return
        if not target.is_file():
            self.send_error(404)
            return
        mime = {
            ".ico": "image/x-icon",
            ".png": "image/png",
            ".svg": "image/svg+xml",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
        }.get(target.suffix.lower(), "application/octet-stream")
        self._send_bytes(target.read_bytes(), mime)

    def _serve_web(self, path):
        target = WEB_DIR / path.lstrip("/")
        if not target.is_file():
            self.send_error(404)
            return
        body = target.read_text(encoding="utf-8")
        if target.suffix == ".js":
            body = body.replace("__TOOL_TOKEN__", TOKEN)
            mime = "application/javascript; charset=utf-8"
        else:
            mime = "text/css; charset=utf-8"
        self._send_bytes(body, mime)

    def do_GET(self):
        self._update_activity()
        try:
            parsed = urlparse(self.path)
            path = parsed.path
            if path in ("/", "/index.html"):
                html_path = WEB_DIR / "index.html"
                html = html_path.read_text(encoding="utf-8").replace("__TOOL_TOKEN__", TOKEN)
                self._send_bytes(html, "text/html; charset=utf-8")
                return
            if path in ("/app.css", "/app.js"):
                self._serve_web(path)
                return
            if path == "/favicon.ico" or path.startswith("/assets/"):
                self._serve_asset(path)
                return
            if path == "/api/ping":
                self._json({"ok": True, "app": APP_NAME, "version": APP_VERSION})
                return
            if not path.startswith("/api/"):
                self.send_error(404)
                return
            if not self._auth():
                return
            if path == "/api/wallpaper":
                with WALL_LOCK:
                    picture = WALLPAPER_PATH.read_bytes() if WALLPAPER_PATH.is_file() else None
                if not picture:
                    self._json({"ok": False, "error": "请先上传一张壁纸"}, 404)
                    return
                self._send_bytes(picture, "image/jpeg")
                return
            if path == "/api/status":
                cfg = load_config()
                self._json({
                    "ok": True,
                    "app": APP_NAME,
                    "app_version": APP_VERSION,
                    "config": cfg,
                    "has_wallpaper": WALLPAPER_PATH.is_file(),
                    "tools": {
                        "yt_dlp": bool(YTDLP),
                        "ffmpeg": bool(FFMPEG),
                        "yt_dlp_version": _tool_version([YTDLP, "--version"]) if YTDLP else "",
                    },
                    "sph": sph_login_snapshot(),
                })
                return
            if path == "/api/sph/status":
                payload = {"ok": True}
                payload.update(sph_login_snapshot())
                self._json(payload)
                return
            match = re.match(r"^/api/task/([0-9a-f]+)$", path)
            if match:
                task = TASKS.get(match.group(1))
                if not task:
                    self._json({"ok": False, "error": "任务不存在"}, 404)
                    return
                self._json({"ok": True, "task": task.snapshot()})
                return
            self._json({"ok": False, "error": "接口不存在"}, 404)
        except Exception as exc:
            logger.exception("GET failed")
            self._json({"ok": False, "error": str(exc)}, 500)

    def do_POST(self):
        self._update_activity()
        parsed = urlparse(self.path)
        path = parsed.path
        if not path.startswith("/api/"):
            self.send_error(404)
            return
        if not self._auth():
            return
        try:
            if path == "/api/wallpaper":
                length = int(self.headers.get("Content-Length") or 0)
                if self.headers.get_content_type() != "image/jpeg" or not 0 < length <= MAX_IMAGE_BYTES:
                    raise ValueError("请选择有效的壁纸图片，处理后不能超过 16 MB")
                data = self.rfile.read(length)
                if len(data) != length:
                    raise ValueError("壁纸未传输完成，请重试")
                store_wallpaper(data)
                self._json({"ok": True})
                return
            body = self._read_json()
            if path == "/api/save-asset":
                self._json({"ok": True, **save_asset(body)})
                return
            if path == "/api/info":
                info = build_info(body.get("url"), body.get("cookies") or "none")
                register_assets(info)
                self._json({"ok": True, "info": info})
                return
            if path == "/api/download":
                task_id = create_task(body)
                self._json({"ok": True, "task_id": task_id})
                return
            match = re.match(r"^/api/task/([0-9a-f]+)/cancel$", path)
            if match:
                cancel_task(match.group(1))
                self._json({"ok": True})
                return
            if path == "/api/sph/login":
                start_sph_login()
                payload = {"ok": True}
                payload.update(sph_login_snapshot())
                self._json(payload)
                return
            if path == "/api/sph/logout":
                sph_logout()
                payload = {"ok": True}
                payload.update(sph_login_snapshot())
                self._json(payload)
                return
            if path == "/api/sph/cookie":
                sph_save_cookie(body.get("cookie") or "")
                _sph_set_login("idle", "")
                payload = {"ok": True}
                payload.update(sph_login_snapshot())
                self._json(payload)
                return
            if path == "/api/config":
                cfg = {}
                if isinstance(body.get("save_dir"), str) and body["save_dir"].strip():
                    cfg["save_dir"] = body["save_dir"].strip().strip('"')
                if "cover_dir" in body:
                    if not valid_cover_dir(body["cover_dir"]):
                        raise ValueError("请选择有效的封面保存文件夹")
                    cfg["cover_dir"] = body["cover_dir"]
                if body.get("quality") in QUALITY_CHOICES:
                    cfg["quality"] = body["quality"]
                if body.get("cookies") in COOKIE_CHOICES:
                    cfg["cookies"] = body["cookies"]
                if "wallpaper" in body:
                    mode = body["wallpaper"]
                    if mode not in ("default", "plain", "custom"):
                        raise ValueError("未知的壁纸选项")
                    if mode == "custom" and not WALLPAPER_PATH.is_file():
                        raise ValueError("请先上传一张壁纸")
                    cfg["wallpaper"] = mode
                cfg = save_config(cfg)
                self._json({"ok": True, "config": cfg})
                return
            if path == "/api/open-folder":
                open_folder(body.get("path") or load_config().get("save_dir"))
                self._json({"ok": True})
                return
            if path == "/api/pick-folder":
                result = pick_folder(
                    str(body.get("initial") or load_config().get("save_dir") or ""),
                    kind=body.get("kind", "video"),
                )
                self._json({"ok": True, "path": result})
                return
            if path == "/api/shutdown":
                if has_active_tasks():
                    self._json({"ok": False, "error": "当前有下载任务在进行，请先等待完成或取消"}, 409)
                    return
                if sph_login_snapshot().get("status") == "running":
                    self._json({"ok": False, "error": "视频号登录窗口正在等待扫码，请先完成或关闭登录窗口"}, 409)
                    return
                self._json({"ok": True})
                threading.Thread(target=_shutdown, daemon=True).start()
                return
            self._json({"ok": False, "error": "接口不存在"}, 404)
        except YouTubeVerification as exc:
            details = exc.verification
            details["title"] = youtube_preview(details["video_id"])
            self._json({"ok": False, "error": str(exc), "verification": details}, 400)
        except Exception as exc:
            logger.exception("POST %s failed", path)
            message = str(exc) or "请求失败"
            self._json({"ok": False, "error": message}, 400)


def _tool_version(cmd):
    try:
        proc = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=10, env=tool_env(), creationflags=CREATE_NO_WINDOW,
        )
        return _clean_text(_decode(proc.stdout)).splitlines()[0]
    except Exception:
        return ""


def _shutdown():
    time.sleep(0.05)
    try:
        if httpd_ref:
            httpd_ref.shutdown()
    except Exception:
        logger.exception("shutdown failed")


def open_ui(port):
    url = "http://127.0.0.1:%d/" % int(port)
    if os.name == "nt":
        edge_candidates = [
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        ]
        for exe in edge_candidates:
            if Path(exe).is_file():
                try:
                    subprocess.Popen(
                        [exe, "--app=" + url, "--window-size=1180,880", "--no-first-run"],
                        close_fds=True,
                    )
                    return
                except Exception:
                    logger.exception("Edge app mode failed")
    try:
        webbrowser.open(url)
    except Exception:
        logger.exception("open browser failed")


def idle_watchdog(server):
    global LAST_ACTIVITY
    while True:
        time.sleep(60)
        try:
            if time.time() - LAST_ACTIVITY > 6 * 3600 and not has_active_tasks():
                logger.info("idle shutdown")
                server.shutdown()
                return
        except Exception:
            logger.exception("idle watchdog error")


def serve(no_browser=False, preferred_port=0):
    global httpd_ref, LAST_ACTIVITY
    setup_logging()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    last_boot = time.strftime("%Y-%m-%d %H:%M:%S")
    logger.info("starting video-downloader %s at %s", APP_VERSION, last_boot)
    try:
        server = ThreadingHTTPServer(("127.0.0.1", preferred_port), Handler)
    except OSError:
        if not preferred_port:
            raise
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    httpd_ref = server
    LAST_ACTIVITY = time.time()
    try:
        _write_runtime()
    except Exception:
        logger.exception("write runtime failed")
    port = server.server_address[1]
    logger.info("listening on http://127.0.0.1:%d/", port)
    if not no_browser:
        threading.Timer(0.5, open_ui, args=(port,)).start()
    threading.Thread(target=idle_watchdog, args=(server,), daemon=True).start()
    try:
        server.serve_forever()
    finally:
        try:
            server.server_close()
        except Exception:
            pass
        _remove_runtime()
        httpd_ref = None
        logger.info("stopped")
