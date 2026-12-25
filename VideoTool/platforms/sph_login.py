# -*- coding: utf-8 -*-
"""视频号登录助手：独立 Edge 配置目录 + 元宝扫码，经 CDP 取 Cookie。"""
from __future__ import annotations

import asyncio
import json
import socket
import subprocess
import threading
import time
from pathlib import Path

import requests

from core import (
    CREATE_NO_WINDOW, SPH_COOKIE_PATH, SPH_PROFILE_DIR, logger
)
from platforms.sph import sph_has_cookie, sph_save_cookie


SPH_LOGIN_LOCK = threading.RLock()


SPH_LOGIN_STATE = {"status": "idle", "message": ""}


SPH_LOGIN_PROC = None


def _edge_executable():
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for exe in candidates:
        if Path(exe).is_file():
            return exe
    return None


def sph_login_snapshot():
    with SPH_LOGIN_LOCK:
        status = SPH_LOGIN_STATE.get("status", "idle")
        message = SPH_LOGIN_STATE.get("message", "")
    return {"has_cookie": sph_has_cookie(), "status": status, "message": message}


def _sph_set_login(status, message=""):
    with SPH_LOGIN_LOCK:
        SPH_LOGIN_STATE["status"] = status
        SPH_LOGIN_STATE["message"] = message


def _pick_local_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


def _cdp_get_cookies(ws_url):
    import websockets

    async def fetch():
        async with websockets.connect(
            ws_url, max_size=8 * 1024 * 1024, open_timeout=8, close_timeout=2
        ) as ws:
            await ws.send(json.dumps({"id": 1, "method": "Network.getAllCookies"}))
            for _ in range(60):
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=1.0))
                if msg.get("id") == 1:
                    return (msg.get("result") or {}).get("cookies") or []
        return []

    return asyncio.run(fetch())


def _sph_login_worker(port, proc, timeout=300):
    global SPH_LOGIN_PROC
    deadline = time.time() + timeout
    last_error = ""
    success = False
    try:
        while time.time() < deadline:
            if proc.poll() is not None:
                last_error = "登录窗口已关闭"
                break
            try:
                targets = requests.get(
                    "http://127.0.0.1:%d/json/list" % port, timeout=1.5
                ).json()
            except Exception:
                time.sleep(1.2)
                continue
            pages = [
                t for t in targets
                if isinstance(t, dict) and t.get("type") == "page"
                and t.get("webSocketDebuggerUrl")
            ]
            if not pages:
                time.sleep(1.2)
                continue
            pages.sort(key=lambda t: 0 if "yuanbao.tencent.com" in (t.get("url") or "") else 1)
            try:
                cookies = _cdp_get_cookies(pages[0]["webSocketDebuggerUrl"])
            except Exception:
                time.sleep(1.2)
                continue
            cmap = {}
            for cookie in cookies:
                domain = str(cookie.get("domain") or "")
                if "tencent.com" not in domain:
                    continue
                name = str(cookie.get("name") or "")
                value = cookie.get("value")
                if name and value is not None:
                    cmap[name] = str(value)
            if cmap.get("hy_user") and cmap.get("hy_token"):
                cookie_str = "; ".join("%s=%s" % (k, v) for k, v in cmap.items())
                try:
                    sph_save_cookie(cookie_str)
                    success = True
                    break
                except Exception as exc:
                    last_error = str(exc)
                    break
            time.sleep(1.2)
    except Exception as exc:
        last_error = str(exc)
    finally:
        try:
            if proc.poll() is None:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=10, creationflags=CREATE_NO_WINDOW,
                )
        except Exception:
            pass
        SPH_LOGIN_PROC = None
        if success:
            _sph_set_login("success", "已登录元宝，视频号可以下载了")
            logger.info("sph login success")
        else:
            if time.time() >= deadline:
                _sph_set_login("timeout", "登录窗口已超时，请重新点击扫码登录")
            else:
                _sph_set_login("error", last_error or "登录未完成，请重试")
            logger.info("sph login ended: %s", last_error or "timeout")


def start_sph_login():
    global SPH_LOGIN_PROC
    with SPH_LOGIN_LOCK:
        if SPH_LOGIN_STATE.get("status") == "running":
            return sph_login_snapshot()
        SPH_LOGIN_STATE["status"] = "running"
        SPH_LOGIN_STATE["message"] = "请在弹出的 Edge 窗口中用微信扫码登录元宝"
    edge = _edge_executable()
    if not edge:
        _sph_set_login("error", "未找到 Microsoft Edge，无法打开登录窗口")
        raise RuntimeError("未找到 Microsoft Edge")
    port = _pick_local_port()
    logger.info("sph login window CDP port: %s", port)
    try:
        SPH_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
        proc = subprocess.Popen(
            [
                edge,
                "--remote-debugging-port=%d" % port,
                "--user-data-dir=%s" % str(SPH_PROFILE_DIR),
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-sync",
                "--new-window",
                "https://yuanbao.tencent.com/",
            ],
            close_fds=True,
        )
    except Exception as exc:
        _sph_set_login("error", "无法打开登录窗口：%s" % exc)
        raise RuntimeError("无法打开登录窗口：%s" % exc)
    SPH_LOGIN_PROC = proc
    threading.Thread(
        target=_sph_login_worker, args=(port, proc), daemon=True
    ).start()
    return sph_login_snapshot()


def sph_logout():
    with SPH_LOGIN_LOCK:
        if SPH_LOGIN_STATE.get("status") == "running":
            raise ValueError("登录窗口正在进行，请先完成或关闭登录窗口")
    try:
        if SPH_COOKIE_PATH.exists():
            SPH_COOKIE_PATH.unlink()
    except Exception:
        pass
    _sph_set_login("idle", "")
    return True
