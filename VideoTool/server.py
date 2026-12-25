# -*- coding: utf-8 -*-
"""Local HTML video downloader backend.

Listens on 127.0.0.1 only. The browser UI talks to this service.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import random
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote, quote

import requests
import still_media

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "web"
DATA_DIR = BASE_DIR / "data"
ASSETS_DIR = BASE_DIR / "assets"
BIN_DIR = BASE_DIR / "bin"
RUNTIME_PATH = DATA_DIR / "runtime.json"
CONFIG_PATH = DATA_DIR / "config.json"
LOG_PATH = DATA_DIR / "server.log"

APP_NAME = "video-downloader"
APP_VERSION = "1.6.6"
TOKEN_PATH = DATA_DIR / "token.txt"
SPH_COOKIE_PATH = DATA_DIR / "sph_cookie.txt"
SPH_PROFILE_DIR = DATA_DIR / "sph-edge-profile"


def _load_or_create_token():
    """Keep the local auth token stable across service restarts."""
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        if TOKEN_PATH.exists():
            value = TOKEN_PATH.read_text(encoding="utf-8").strip()
            if re.fullmatch(r"[0-9a-f]{32,128}", value):
                return value
        value = secrets.token_hex(24)
        TOKEN_PATH.write_text(value, encoding="utf-8")
        return value
    except Exception:
        return secrets.token_hex(24)


TOKEN = _load_or_create_token()

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
HEADERS_BILI = {
    "User-Agent": UA,
    "Referer": "https://www.bilibili.com/",
}

PICK_LOCK = threading.Lock()
TASKS_LOCK = threading.RLock()
TASKS = {}
LAST_ACTIVITY = time.time()
httpd_ref = None
logger = logging.getLogger("video-downloader")


# ---------------------------------------------------------------------------
# paths / config / logging
# ---------------------------------------------------------------------------

def _find_exe(name, candidates):
    for candidate in candidates:
        try:
            p = Path(candidate)
            if p.is_file():
                return str(p)
        except Exception:
            pass
    return shutil.which(name)


YTDLP = str(BIN_DIR / "yt-dlp.exe")
FFMPEG_DIR = str(BIN_DIR)
FFMPEG = str(BIN_DIR / "ffmpeg.exe")
NODE = str(BIN_DIR / "node.exe")
SPH_SIGN_JS = BIN_DIR / "sph_sign.mjs"

SPH_LOGIN_LOCK = threading.RLock()
SPH_LOGIN_STATE = {"status": "idle", "message": ""}
SPH_LOGIN_PROC = None


def _desktop_dir():
    home = Path.home()
    for candidate in (home / "Desktop", home / "OneDrive" / "Desktop"):
        if candidate.exists():
            return candidate
    return home / "Desktop"


DEFAULT_CONFIG = {
    "save_dir": str(_desktop_dir() / "视频下载"),
    "cover_dir": "",
    "quality": "best",
    "cookies": "none",
}
QUALITY_CHOICES = ("best", "1080", "720", "480", "360", "audio")
COOKIE_CHOICES = ("none", "edge", "chrome", "firefox")


def setup_logging():
    if logger.handlers:
        return
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    logger.setLevel(logging.INFO)
    handler = RotatingFileHandler(
        str(LOG_PATH), maxBytes=1_000_000, backupCount=2, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)


def valid_cover_dir(value):
    return isinstance(value, str) and "\x00" not in value and (not value or Path(value).is_absolute())


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            if isinstance(raw.get("save_dir"), str) and raw["save_dir"].strip():
                cfg["save_dir"] = raw["save_dir"]
            if valid_cover_dir(raw.get("cover_dir")):
                cfg["cover_dir"] = raw["cover_dir"]
            if raw.get("quality") in QUALITY_CHOICES:
                cfg["quality"] = raw["quality"]
            if raw.get("cookies") in COOKIE_CHOICES:
                cfg["cookies"] = raw["cookies"]
            if raw.get("wallpaper") in ("default", "plain", "custom"):
                cfg["wallpaper"] = raw["wallpaper"]
    except Exception:
        pass
    return cfg


CONFIG_LOCK = threading.Lock()


def save_config(changes):
    with CONFIG_LOCK:
        cfg = load_config()
        cfg.update(changes)
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(str(tmp), str(CONFIG_PATH))
        return cfg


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


# ---------------------------------------------------------------------------
# URL / platform helpers
# ---------------------------------------------------------------------------

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)
BV_RE = re.compile(r"(BV[0-9A-Za-z]{10})")
AV_RE = re.compile(r"/video/av(\d+)", re.I)
INVALID_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
RESERVED_WIN = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}
TRAIL_PUNCT = "，。；！？、）》】」』,.;!?)"

QUALITY_FORMATS = {
    "best": "bv*+ba/b",
    "1080": "bv*[height<=1080]+ba/b[height<=1080]",
    "720": "bv*[height<=720]+ba/b[height<=720]",
    "480": "bv*[height<=480]+ba/b[height<=480]",
    "360": "bv*[height<=360]+ba/b[height<=360]",
}
QN_LABEL = {
    6: "240P", 16: "360P", 32: "480P", 64: "720P", 80: "1080P",
    112: "1080P+", 116: "1080P60", 120: "4K", 125: "HDR", 126: "杜比",
}
PLATFORM_LABELS = {
    "bilibili": "哔哩哔哩",
    "bili": "哔哩哔哩",
    "douyin": "抖音",
    "xiaohongshu": "小红书",
    "weibo": "微博",
    "ixigua": "西瓜视频",
    "xigua": "西瓜视频",
    "youtube": "YouTube",
    "tiktok": "TikTok",
    "instagram": "Instagram",
    "twitter": "X / Twitter",
    "ketangpai": "课堂派",
}


class SelectionChanged(RuntimeError):
    pass


class PartialDownload(RuntimeError):
    pass


def _verify_media_type(task, media_type, selected_images):
    expected = "images" if selected_images is not None else task.expected_media_type
    if expected and (media_type or "video") != expected:
        raise SelectionChanged("作品类型已变化，请重新解析后选择保存内容。")


class Cancelled(Exception):
    pass


class SphLoginRequired(RuntimeError):
    pass


class SphLoginExpired(RuntimeError):
    pass


class SphRateLimited(RuntimeError):
    pass


def extract_url(text):
    if not isinstance(text, str):
        return None
    text = re.sub(r"(https?)\\(?=://)", r"\1", text.strip(), flags=re.I)
    # A copied Markdown autolink may contain the same URL twice.
    text = re.sub(r"\[(https?://[^\s\]]+)\]\(\1\)", r"\1", text, flags=re.I)
    match = URL_RE.search(text)
    if match:
        return _normalize_douyin_web_url(match.group(0).rstrip(TRAIL_PUNCT))
    match = BV_RE.search(text)
    if match:
        return "https://www.bilibili.com/video/" + match.group(1)
    return None


def is_bilibili_host(url):
    host = (urlparse(url).hostname or "").lower()
    return host in ("bilibili.com", "b23.tv", "bili2233.cn") or host.endswith(
        (".bilibili.com", ".b23.tv", ".bili2233.cn")
    )


def _resolve_b23(url):
    host = (urlparse(url).hostname or "").lower()
    if host not in ("b23.tv", "bili2233.cn") and not host.endswith((".b23.tv", ".bili2233.cn")):
        return url
    try:
        resp = requests.get(url, headers=HEADERS_BILI, timeout=15, allow_redirects=True, stream=True)
        final_url = resp.url
        resp.close()
        return final_url
    except Exception:
        return url


def parse_bili_ref(url):
    resolved = _resolve_b23(url)
    parsed = urlparse(resolved)
    path = parsed.path
    bvid = None
    aid = None
    match = re.search(r"/video/(BV[0-9A-Za-z]{10})", path)
    if match:
        bvid = match.group(1)
    else:
        match = AV_RE.search(path)
        if match:
            aid = int(match.group(1))
    query = parse_qs(parsed.query)
    if not bvid and not aid:
        if query.get("bvid"):
            m = BV_RE.search(query["bvid"][0])
            if m:
                bvid = m.group(1)
        if not bvid and query.get("aid"):
            try:
                aid = int(query["aid"][0])
            except Exception:
                pass
    if not bvid and not aid:
        return None
    page = 0
    if query.get("p"):
        try:
            page = int(query["p"][0])
        except Exception:
            page = 0
    return {"resolved_url": resolved, "bvid": bvid, "aid": aid, "p": page}


def platform_label(key):
    raw = (key or "").strip()
    lower = raw.lower()
    for needle, label in PLATFORM_LABELS.items():
        if needle in lower:
            return label
    return raw or "视频"


def sanitize_filename(name, limit=120):
    name = INVALID_CHARS.sub("_", str(name or "")).strip()
    name = re.sub(r"\s+", " ", name).strip(" .")
    if not name:
        name = "video"
    if name.split(".", 1)[0].rstrip().upper() in RESERVED_WIN:
        name = "_" + name
    if len(name) > limit:
        name = name[:limit].rstrip(" .")
    return name or "video"


def unique_path(path):
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    for i in range(2, 10000):
        candidate = path.with_name("%s (%d)%s" % (stem, i, suffix))
        if not candidate.exists():
            return candidate
    raise RuntimeError("无法生成唯一文件名")


def _decode(data):
    if data is None:
        return ""
    if isinstance(data, bytes):
        try:
            return data.decode("utf-8")
        except Exception:
            return data.decode("utf-8", errors="replace")
    return str(data)


def _clean_text(text):
    return ANSI_RE.sub("", text or "").strip()


def _extract_error(data):
    text = _decode(data)
    lines = [_clean_text(line) for line in text.splitlines() if line.strip()]
    for line in reversed(lines):
        if "ERROR:" in line:
            return line.split("ERROR:", 1)[1].strip()
    return lines[-1] if lines else "未知错误"


def tool_env():
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


def cookie_args(cookies):
    if cookies in ("edge", "chrome", "firefox"):
        return ["--cookies-from-browser", cookies]
    return []


def is_youtube_host(url):
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    return host in {"youtu.be", "www.youtu.be", "youtube.com", "www.youtube.com",
                    "m.youtube.com", "music.youtube.com", "youtube-nocookie.com",
                    "www.youtube-nocookie.com"}


def youtube_video_id(url):
    if not is_youtube_host(url):
        return ""
    parsed = urlparse(url)
    pieces = parsed.path.strip("/").split("/")
    if parsed.hostname.rstrip(".") in ("youtu.be", "www.youtu.be"):
        value = pieces[0]
    elif len(pieces) >= 2 and pieces[0] in ("shorts", "live", "embed", "v"):
        value = pieces[1]
    else:
        value = parse_qs(parsed.query).get("v", [""])[0]
    return value if re.fullmatch(r"[A-Za-z0-9_-]{11}", value) else ""


def ytdlp_options(url, cookies):
    opts = cookie_args(cookies)
    if NODE and is_youtube_host(url):
        opts += ["--js-runtimes", "node:" + NODE]
    return opts


class YouTubeVerification(RuntimeError):
    def __init__(self, url, message, reason):
        super().__init__(message)
        self.verification = {"video_id": youtube_video_id(url), "reason": reason}


def ytdlp_error(url, message):
    if not is_youtube_host(url):
        return RuntimeError(message)
    detail = message.lower().replace("’", "'")
    if any(marker in detail for marker in (
            "not a bot", "不是机器人", "不是機器人", "unusual traffic")):
        return YouTubeVerification(url, "YouTube 要求确认你是真人。请打开原视频，在浏览器里完成验证并确认能播放。", "challenge")
    if any(marker in detail for marker in (
            "could not copy chrome cookie database", "could not find chrome cookies database",
            "could not find edge cookies database", "could not find firefox cookies database",
            "failed to decrypt with dpapi", "unable to decrypt", "database is locked",
            "could not find firefox profile", "could not find cookies database")):
        return YouTubeVerification(url, "无法读取所选浏览器的登录状态。请确认使用了正确的浏览器，或改用已登录的 Firefox。", "browser")
    return RuntimeError(message)


def youtube_preview(video_id):
    """仅请求公开标题。预览不能用于判断是否有下载权限。"""
    if not video_id:
        return ""
    try:
        response = requests.get("https://www.youtube.com/oembed", params={
            "url": "https://www.youtube.com/watch?v=" + video_id, "format": "json",
        }, timeout=(2, 3), allow_redirects=False)
        if response.status_code == 200:
            data = response.json()
            if isinstance(data, dict) and isinstance(data.get("title"), str):
                return data["title"][:240]
    except (requests.RequestException, ValueError):
        pass  # 可选的公开标题获取失败时仍保留验证入口。
    return ""


def fmt_speed(bps):
    if not bps:
        return ""
    if bps < 1024:
        return "%.0f B/s" % bps
    if bps < 1024 * 1024:
        return "%.1f KiB/s" % (bps / 1024.0)
    return "%.2f MiB/s" % (bps / 1024.0 / 1024.0)


def fmt_eta(seconds):
    if seconds is None:
        return ""
    seconds = max(int(seconds), 0)
    if seconds >= 3600:
        return "%d:%02d:%02d" % (seconds // 3600, (seconds % 3600) // 60, seconds % 60)
    return "%02d:%02d" % (seconds // 60, seconds % 60)


def _clean_stat(value):
    value = (value or "").strip()
    upper = value.upper()
    if not value or upper in ("NA", "N/A", "UNKNOWN", "NONE"):
        return ""
    if "UNKNOWN" in upper:
        return ""
    return value


# ---------------------------------------------------------------------------
# Bilibili
# ---------------------------------------------------------------------------

def bilibili_view(bvid=None, aid=None):
    params = {"bvid": bvid} if bvid else {"aid": aid}
    resp = requests.get(
        "https://api.bilibili.com/x/web-interface/view",
        params=params,
        headers=HEADERS_BILI,
        timeout=20,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(data.get("message") or ("B站接口错误 code=%s" % data.get("code")))
    return data.get("data") or {}


def bilibili_info(url):
    ref = parse_bili_ref(url)
    if not ref:
        return None
    data = bilibili_view(ref.get("bvid"), ref.get("aid"))
    pages = data.get("pages") or []
    parts = []
    for i, page in enumerate(pages):
        parts.append({
            "index": int(page.get("page") or (i + 1)),
            "title": page.get("part") or ("P%d" % (i + 1)),
            "duration": page.get("duration") or 0,
        })
    thumb = data.get("pic") or ""
    if thumb.startswith("http://"):
        thumb = "https://" + thumb[len("http://"):]
    bvid = data.get("bvid") or ref.get("bvid")
    canonical = (
        "https://www.bilibili.com/video/%s" % bvid
        if bvid
        else "https://www.bilibili.com/video/av%s" % data.get("aid", ref.get("aid"))
    )
    return {
        "source": "bilibili",
        "platform": "哔哩哔哩",
        "title": data.get("title") or "未命名视频",
        "caption": make_caption(data.get("title"), data.get("desc")),
        "uploader": (data.get("owner") or {}).get("name") or "",
        "duration": data.get("duration") or 0,
        "thumbnail": thumb,
        "media_type": "video",
        "images": [],
        "image_count": 0,
        "is_playlist": len(pages) > 1,
        "playlist_count": len(pages),
        "parts": parts,
        "current_page": int(ref.get("p") or 0),
        "original_url": url,
        "canonical_url": canonical,
        "bvid": bvid,
        "aid": data.get("aid") or ref.get("aid"),
    }


def _bili_playurl(bvid, aid, cid, qn):
    params = {"cid": cid, "qn": qn, "platform": "html5", "high_quality": 1}
    if bvid:
        params["bvid"] = bvid
    else:
        params["avid"] = aid
    resp = requests.get(
        "https://api.bilibili.com/x/player/playurl",
        params=params,
        headers=HEADERS_BILI,
        timeout=20,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(data.get("message") or ("B站播放接口错误 code=%s" % data.get("code")))
    return data.get("data") or {}


# ---------------------------------------------------------------------------
# Kuaishou
# ---------------------------------------------------------------------------

KS_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)
KS_HEADERS = {
    "User-Agent": KS_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Referer": "https://v.kuaishou.com/",
}
KS_INIT_RE = re.compile(r"window\.INIT_STATE\s*=\s*(.*?)</script>", re.S)
KS_PHOTO_RE = re.compile(r"/fw/photo/([A-Za-z0-9_-]+)")


def _https_url(value):
    value = str(value or "").strip()
    if value.startswith("//"):
        return "https:" + value
    if value.startswith("http://"):
        return "https://" + value[len("http://"):]
    if value.startswith("https://"):
        return value
    return ""


def is_kuaishou_host(url):
    host = (urlparse(url).hostname or "").lower()
    return (
        host.endswith("kuaishou.com")
        or host.endswith("kuaishou.cn")
        or host.endswith("chenzhongtech.com")
        or host.endswith("gifshow.com")
        or host.endswith("gifshow.cn")
    )


def _ks_find_photo(state, wanted_id=None):
    if not isinstance(state, dict):
        return None
    first = None
    for value in state.values():
        if not isinstance(value, dict):
            continue
        photo = value.get("photo")
        if not isinstance(photo, dict):
            continue
        if wanted_id and str(photo.get("photoId") or "") == wanted_id:
            return photo
        if first is None:
            first = photo
    return first


def _ks_cover(photo):
    for item in photo.get("coverUrls") or []:
        if isinstance(item, dict):
            url = item.get("url")
        else:
            url = item
        if url:
            return _https_url(url)
    return ""


def _ks_video_urls(photo):
    urls = []
    for item in photo.get("mainMvUrls") or []:
        if isinstance(item, dict):
            url = item.get("url")
        else:
            url = item
        if isinstance(url, str) and url and url not in urls:
            urls.append(url)
    return urls


def _ks_atlas_images(photo):
    urls = []

    def add_url(value):
        url = _https_url(value)
        if url and url not in urls:
            urls.append(url)

    atlases = []
    ext = photo.get("ext_params") or photo.get("extParams") or {}
    if isinstance(ext, dict) and isinstance(ext.get("atlas"), dict):
        atlases.append(ext["atlas"])
    if isinstance(photo.get("atlas"), dict):
        atlases.append(photo["atlas"])
    for atlas in atlases:
        cdn = ""
        for item in atlas.get("cdnList") or []:
            if isinstance(item, dict):
                candidate = item.get("cdn") or item.get("url") or ""
            else:
                candidate = item if isinstance(item, str) else ""
            if candidate:
                cdn = str(candidate).strip()
                break
        host = cdn.replace("https://", "").replace("http://", "").strip("/")
        for path in atlas.get("list") or []:
            if not isinstance(path, str) or not path:
                continue
            if path.startswith("http://") or path.startswith("https://"):
                add_url(path)
            elif host:
                add_url("https://" + host + "/" + path.lstrip("/"))

    if not urls:
        # Some image posts keep absolute atlas URLs in a nested structure.
        def walk(value):
            if isinstance(value, dict):
                for item in value.values():
                    walk(item)
            elif isinstance(value, list):
                for item in value:
                    walk(item)
            elif isinstance(value, str) and value.startswith("http") and "/ufile/atlas/" in value:
                add_url(value)

        walk(photo)
    return urls


def kuaishou_resolve(url):
    """Resolve a Kuaishou share URL through the mobile INIT_STATE page."""
    last_error = None
    for _ in range(3):
        session = requests.Session()
        try:
            resp = session.get(url, headers=KS_HEADERS, timeout=20, allow_redirects=True)
            resp.raise_for_status()
            page_url = resp.url
            text = resp.text
            match = KS_INIT_RE.search(text)
            if not match:
                real_url = page_url.replace("/fw/long-video/", "/fw/photo/")
                page = session.get(real_url, headers=KS_HEADERS, timeout=20)
                page.raise_for_status()
                page_url = page.url
                text = page.text
                match = KS_INIT_RE.search(text)
            if not match:
                last_error = "分享页未返回 INIT_STATE（可能链接已失效）"
                time.sleep(0.6)
                continue
            data = json.loads(match.group(1).strip())
            wanted = None
            m = KS_PHOTO_RE.search(page_url or "")
            if m:
                wanted = m.group(1)
            photo = _ks_find_photo(data, wanted)
            if not photo:
                last_error = "分享页中没有找到作品数据"
                time.sleep(0.6)
                continue
            return photo, page_url
        except Exception as exc:
            last_error = exc
            time.sleep(0.6)
    if isinstance(last_error, Exception):
        raise RuntimeError("快手解析失败：%s" % last_error)
    raise RuntimeError("快手解析失败：%s" % (last_error or "分享页已改版"))


def _ks_summary(photo):
    caption = str(photo.get("caption") or "").strip()
    user_name = str(photo.get("userName") or "").replace("\u3164", "").strip()
    try:
        duration = float(photo.get("duration") or 0) / 1000.0
    except Exception:
        duration = 0
    urls = _ks_video_urls(photo)
    images = [] if urls else _ks_atlas_images(photo)
    if urls:
        media_type = "video"
    elif images:
        media_type = "images"
    else:
        raise RuntimeError("无法从快手作品中找到视频或图集图片（可能已删除或为直播）")
    return {
        "title": caption or ("快手视频" if media_type == "video" else "快手图集"),
        "uploader": user_name,
        "duration": duration if media_type == "video" else 0,
        "thumbnail": _ks_cover(photo) or (images[0] if images else ""),
        "urls": urls,
        "images": images,
        "media_type": media_type,
        "photo_id": str(photo.get("photoId") or ""),
    }


def kuaishou_info(url):
    photo, page_url = kuaishou_resolve(url)
    summary = _ks_summary(photo)
    images = summary.get("images") or []
    return {
        "source": "kuaishou",
        "platform": "快手",
        "title": summary["title"],
        "caption": str(photo.get("caption") or "").strip(),
        "uploader": summary["uploader"],
        "duration": summary["duration"],
        "thumbnail": summary["thumbnail"],
        "media_type": summary.get("media_type") or "video",
        "images": [
            {"index": index, "url": image_url}
            for index, image_url in enumerate(images, 1)
        ],
        "image_count": len(images),
        "is_playlist": False,
        "playlist_count": 0,
        "parts": [],
        "current_page": 0,
        "original_url": url,
        "canonical_url": page_url,
        "resolver": "kuaishou-mobile-init-state",
    }


def run_kuaishou_task(task, url, quality, save_dir, selected_images=None):
    photo, page_url = kuaishou_resolve(url)
    summary = _ks_summary(photo)
    title = sanitize_filename(summary["title"])
    task.update(title=summary["title"], item_total=1, item_index=1, current=title)
    task.log("快手解析成功：%s" % summary["title"])
    if summary["uploader"]:
        task.log("作者：%s" % summary["uploader"])
    headers = {"User-Agent": KS_UA, "Referer": page_url or "https://www.kuaishou.com/"}

    _verify_media_type(task, summary.get("media_type"), selected_images)
    if summary.get("media_type") == "images":
        images = summary.get("images") or []
        task.log("识别为快手图集：%d 张图片" % len(images))
        _run_images_task(
            task, images, summary["title"], save_dir,
            headers=headers, selected_indices=selected_images,
        )
        return

    audio_only = quality == "audio"
    if audio_only and not FFMPEG:
        raise RuntimeError("未找到 ffmpeg，无法提取音频")
    if quality not in ("audio", "best"):
        task.log("快手只提供平台默认清晰度，将下载当前最高可用版本")

    out_dir = Path(save_dir)
    last_error = None

    if audio_only:
        temp = out_dir / (".tmp_%s_ks.mp4" % task.id)
        final = unique_path(out_dir / (title + ".mp3"))
        try:
            ok = False
            for video_url in summary["urls"]:
                try:
                    _stream_to_file(task, video_url, temp, 0, 0, 88, title, headers=headers)
                    ok = True
                    break
                except Cancelled:
                    raise
                except Exception as exc:
                    last_error = exc
                    task.log("线路下载失败，尝试下一条：%s" % exc)
            if not ok:
                raise RuntimeError("快手视频下载失败：%s" % (last_error or "无可用线路"))
            task.update(phase="提取音频…")
            _extract_audio(temp, final, task)
            _clean_task_file(temp)
        except Cancelled:
            _clean_task_file(temp)
            raise
        except Exception:
            _clean_task_file(temp)
            raise
    else:
        final = unique_path(out_dir / (title + ".mp4"))
        ok = False
        for video_url in summary["urls"]:
            try:
                _stream_to_file(task, video_url, final, 0, 0, 100, title, headers=headers)
                ok = True
                break
            except Cancelled:
                raise
            except Exception as exc:
                last_error = exc
                task.log("线路下载失败，尝试下一条：%s" % exc)
        if not ok:
            raise RuntimeError("快手视频下载失败：%s" % (last_error or "无可用线路"))

    task.files.append(str(final))
    task.update(percent=100, phase="收尾中…", speed="", eta="")
    task.log("已保存：%s" % final)


# ---------------------------------------------------------------------------
# WeChat Channels (视频号)
# ---------------------------------------------------------------------------

SPH_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
SPH_PREVIEW_HOST = "https://channels.weixin.qq.com"
SPH_PREVIEW_API = SPH_PREVIEW_HOST + "/finder-preview/api/feed/get_feed_info"
YUANBAO_HOST = "https://yuanbao.tencent.com"
YUANBAO_PARSE_API = YUANBAO_HOST + "/api/weixin/get_parse_result"
SPH_AUTH_ERROR_CODES = {"20000", "401", "1001", "20036"}


def is_sph_url(url):
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    if host.endswith("channels.weixin.qq.com") and "/finder-preview/pages/sph" in path:
        return True
    if host.endswith("weixin.qq.com") and "/sph/" in path:
        return True
    return False


def sph_short_id(value):
    text = str(value or "").strip()
    patterns = (
        r"weixin\.qq\.com/sph/([A-Za-z0-9_-]+)",
        r"channels\.weixin\.qq\.com/finder-preview/pages/sph\?[^#\s]*?\bid=([A-Za-z0-9_-]+)",
        r"[?&]id=([A-Za-z0-9_-]+)",
    )
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            return match.group(1)
    if re.fullmatch(r"[A-Za-z0-9_-]{6,32}", text):
        return text
    return None


def _sph_plain(value):
    cleaned = re.sub(r"<[^>]+>", " ", str(value or ""))
    return re.sub(r"\s+", " ", cleaned).strip()


def sph_public_meta(short_id):
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "User-Agent": SPH_UA,
        "Origin": SPH_PREVIEW_HOST,
        "Referer": SPH_PREVIEW_HOST + "/finder-preview/pages/sph?id=" + short_id,
    }
    resp = requests.post(
        SPH_PREVIEW_API,
        json={"baseReq": {"generalToken": ""}, "shortUri": short_id},
        headers=headers,
        timeout=20,
    )
    resp.raise_for_status()
    payload = resp.json()
    if payload.get("errCode") != 0:
        raise RuntimeError(payload.get("errMsg") or ("视频号预览接口错误 %s" % payload.get("errCode")))
    data = payload.get("data") or {}
    feed = data.get("feedInfo") or {}
    author = data.get("authorInfo") or {}
    return {
        "description": feed.get("description") or "",
        "author": author.get("nickname") or "",
        "cover": _https_url(feed.get("coverUrl") or ""),
    }


def sph_parse_cookie(cookie_str):
    result = {}
    for item in re.split(r"[;\r\n]+", cookie_str or ""):
        item = item.strip()
        if "=" in item:
            name, value = item.split("=", 1)
            result[name.strip()] = value.strip()
    return result


def sph_load_cookie():
    try:
        if SPH_COOKIE_PATH.is_file():
            value = SPH_COOKIE_PATH.read_text(encoding="utf-8").strip()
            if value.lower().startswith("cookie:"):
                value = value.split(":", 1)[1].strip()
            cmap = sph_parse_cookie(value)
            if cmap.get("hy_user") and cmap.get("hy_token"):
                return value, cmap
    except Exception:
        logger.exception("load sph cookie failed")
    return "", {}


def sph_has_cookie():
    return bool(sph_load_cookie()[0])


def sph_save_cookie(cookie_str):
    value = str(cookie_str or "").strip()
    if value.lower().startswith("cookie:"):
        value = value.split(":", 1)[1].strip()
    cmap = sph_parse_cookie(value)
    missing = [name for name in ("hy_user", "hy_token") if not cmap.get(name)]
    if missing:
        raise ValueError("元宝 Cookie 缺少必要字段：" + "、".join(missing))
    pieces = []
    seen = set()
    for item in re.split(r"[;\r\n]+", value):
        item = item.strip()
        if not item or "=" not in item:
            continue
        name = item.split("=", 1)[0].strip()
        if not name or name in seen:
            continue
        seen.add(name)
        pieces.append(item)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SPH_COOKIE_PATH.write_text("; ".join(pieces) + "\n", encoding="utf-8")
    return True


def _sph_coerce_duration(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0
    if number > 10000:
        number = number / 1000.0
    if 1 <= number <= 36000:
        return int(round(number))
    return 0


def sph_official_resolve(url, cookie=None):
    short_id = sph_short_id(url)
    if not short_id:
        raise ValueError("无法从链接中识别视频号短码，请使用 weixin.qq.com/sph/ 分享链接")
    cookie_value = cookie or sph_load_cookie()[0]
    if not cookie_value:
        raise SphLoginRequired("尚未配置元宝登录态")
    cmap = sph_parse_cookie(cookie_value)
    user_id = cmap.get("hy_user") or ""
    if not cmap.get("hy_token") or not user_id:
        raise SphLoginExpired("元宝登录态缺少必要字段，请重新扫码登录")

    share_url = "https://weixin.qq.com/sph/" + short_id
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Content-Type": "application/json",
        "Origin": YUANBAO_HOST,
        "Referer": YUANBAO_HOST + "/",
        "User-Agent": SPH_UA,
        "X-Requested-With": "XMLHttpRequest",
        "X-Source": "web",
        "X-Platform": "mac",
        "X-Language": "zh-CN",
        "X-Id": user_id,
        "T-Userid": user_id,
        "Cookie": cookie_value.strip(),
    }
    try:
        resp = requests.post(
            YUANBAO_PARSE_API,
            json={"type": "video_channel_url", "url": share_url, "scene": 1},
            headers=headers,
            timeout=20,
        )
    except requests.RequestException as exc:
        raise RuntimeError("元宝解析请求失败：%s" % exc)
    if resp.status_code in (401, 403):
        raise SphLoginExpired("元宝登录态已失效（HTTP %d），请重新扫码登录" % resp.status_code)
    if resp.status_code != 200:
        raise RuntimeError("元宝解析接口返回 HTTP %d" % resp.status_code)
    try:
        parsed = resp.json()
    except Exception:
        raise RuntimeError("元宝解析接口返回格式异常")
    err_obj = parsed.get("error") if isinstance(parsed.get("error"), dict) else {}
    err_code = str(err_obj.get("code") or parsed.get("code") or "")
    if err_code in SPH_AUTH_ERROR_CODES:
        raise SphLoginExpired("元宝登录态已失效（错误码 %s），请重新扫码登录" % err_code)

    data = parsed.get("data") or {}
    playable = data.get("playable_url") or ""
    export_id = data.get("wx_export_id") or ""
    token = ""
    if playable:
        qs = parse_qs(urlparse(playable).query)
        token = (qs.get("token") or [""])[0]
        export_id = (qs.get("eid") or [export_id])[0] or export_id
    if not token or not export_id:
        message = parsed.get("msg") or parsed.get("message") or ("code=%s" % parsed.get("code"))
        raise RuntimeError("没有拿到视频号临时访问凭据（%s）" % message)

    rid = "%x-%s" % (int(time.time()), "".join(random.choice("0123456789abcdef") for _ in range(8)))
    page = SPH_PREVIEW_HOST + "/finder-preview/pages/feed"
    api_url = SPH_PREVIEW_API + "?_rid=%s&_pageUrl=%s" % (rid, quote(page, safe=":"))
    referer = (
        page + "?entry_card_type=48&comment_scene=39&appid=0"
        "&token=" + quote(token, safe="") +
        "&entry_scene=0&eid=" + quote(export_id, safe="")
    )
    feed_headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Content-Type": "application/json",
        "Origin": SPH_PREVIEW_HOST,
        "Referer": referer,
        "User-Agent": SPH_UA,
    }
    try:
        feed_resp = requests.post(
            api_url,
            json={"baseReq": {"generalToken": token}, "exportId": export_id},
            headers=feed_headers,
            timeout=25,
        )
        feed_resp.raise_for_status()
        feed_json = feed_resp.json()
    except Exception as exc:
        raise RuntimeError("视频号详情请求失败：%s" % exc)
    if feed_json.get("errCode") != 0:
        raise RuntimeError("视频号详情接口错误：%s" % (feed_json.get("errMsg") or feed_json.get("errCode")))
    data2 = feed_json.get("data") or {}
    err2 = data2.get("errMsg") or {}
    if err2.get("type") or _sph_plain(err2.get("title")):
        raise RuntimeError("视频不可播放：%s %s" % (
            _sph_plain(err2.get("title")), _sph_plain(err2.get("content"))
        ))
    feed = data2.get("feedInfo") or {}
    video_url = ""
    for field in ("h264VideoInfo", "h265VideoInfo"):
        candidate = (feed.get(field) or {}).get("videoUrl")
        if candidate:
            video_url = candidate
            break
    if not video_url:
        video_url = feed.get("videoUrl") or ""

    images = []
    for item in feed.get("picInfo") or []:
        if isinstance(item, dict):
            candidate = item.get("url") or item.get("urlDefault") or item.get("urlPre") or ""
        elif isinstance(item, str):
            candidate = item
        else:
            candidate = ""
        candidate = _https_url(candidate)
        if candidate and candidate not in images:
            images.append(candidate)
    if not video_url and not images:
        raise RuntimeError("视频号详情没有返回视频地址或图片（可能是受限内容）")

    duration = 0
    for blob in (feed, feed.get("h264VideoInfo") or {}, feed.get("h265VideoInfo") or {}, data2):
        if not isinstance(blob, dict):
            continue
        for key in ("videoPlayLen", "videoDuration", "duration", "playLen", "videoLen"):
            duration = _sph_coerce_duration(blob.get(key))
            if duration:
                break
        if duration:
            break

    author_info = data2.get("authorInfo") or {}
    cover = _https_url(feed.get("coverUrl") or "")
    title = feed.get("description") or ("视频号视频" if video_url else "视频号图文")
    if video_url:
        return {
            "resolver": "yuanbao",
            "media_type": "video",
            "video_url": video_url,
            "video_urls": [video_url],
            "images": [],
            "title": title,
            "uploader": author_info.get("nickname") or "",
            "duration": duration,
            "thumbnail": cover,
            "file_size": 0,
            "xor_key": None,
            "sid": short_id,
            "share_url": share_url,
        }
    return {
        "resolver": "yuanbao",
        "media_type": "images",
        "video_url": "",
        "video_urls": [],
        "images": images,
        "title": title,
        "uploader": author_info.get("nickname") or "",
        "duration": 0,
        "thumbnail": cover or (images[0] if images else ""),
        "file_size": 0,
        "xor_key": None,
        "sid": short_id,
        "share_url": share_url,
    }


def _wxxz_url_lists(items):
    """Decode 下载马 proxy links and return (originals, proxy fallbacks)."""
    primary = []
    fallback = []
    for item in items or []:
        if isinstance(item, dict):
            item = item.get("url") or item.get("resource_url") or ""
        if not isinstance(item, str) or not item.startswith("http"):
            continue
        decoded = item
        proxy = ""
        try:
            parsed = urlparse(item)
            host = (parsed.hostname or "").lower()
            if ("bajieai" in host or host.startswith("daili.")) and parsed.path.endswith("download.php"):
                qs = parse_qs(parsed.query)
                original = (qs.get("url") or [""])[0]
                if original.startswith("http"):
                    decoded = original
                    proxy = item
        except Exception:
            pass
        if decoded not in primary:
            primary.append(decoded)
        if proxy and proxy not in fallback:
            fallback.append(proxy)
    return primary, fallback


def _sph_wxxz_resolve(url):
    """Anonymous Channels resolver used by the public 下载马 frontend."""
    short_id = sph_short_id(url)
    if not short_id:
        raise ValueError("无法从链接中识别视频号短码")
    share_url = "https://weixin.qq.com/sph/" + short_id
    headers = {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "Origin": "https://wxxz.cn",
        "Referer": "https://wxxz.cn/",
    }
    try:
        resp = requests.post(
            "https://wxxz.cn/api/downloadma/parse",
            json={"text": share_url},
            headers=headers,
            timeout=45,
        )
    except requests.RequestException as exc:
        logger.warning("sph public station request failed: %s", type(exc).__name__)
        raise RuntimeError("公共解析站暂时无法连接")
    if resp.status_code in (401, 403):
        raise SphRateLimited("公共解析站要求登录或暂时限制访问")
    if resp.status_code == 429:
        raise SphRateLimited("公共解析站请求过于频繁")
    if resp.status_code != 200:
        raise RuntimeError("公共解析站返回 HTTP %d" % resp.status_code)
    try:
        data = resp.json()
    except Exception:
        raise RuntimeError("公共解析站返回格式异常")
    if not isinstance(data, dict):
        raise RuntimeError("公共解析站返回格式异常")
    if data.get("success") is False:
        message = str(data.get("error") or data.get("detail") or data.get("message") or "解析失败")
        if any(word in message for word in ("频繁", "限制", "上限", "limit")):
            raise SphRateLimited(message)
        raise RuntimeError(message)
    video_primary, video_proxy = _wxxz_url_lists(data.get("videos") or [])
    image_primary, image_proxy = _wxxz_url_lists(data.get("images") or [])
    if not video_primary and video_proxy:
        video_primary = list(video_proxy)
    if not image_primary and image_proxy:
        image_primary = list(image_proxy)
    video_urls = video_primary + [u for u in video_proxy if u not in video_primary]
    images = image_primary or image_proxy

    if not video_urls and not images:
        message = str(data.get("error") or data.get("detail") or data.get("message") or "公共解析站没有返回视频或图片")
        raise RuntimeError(message)

    base_result = {
        "resolver": "wxxz",
        "title": data.get("title") or "",
        "uploader": "",
        "duration": 0,
        "thumbnail": _https_url(data.get("cover") or ""),
        "file_size": 0,
        "xor_key": None,
        "sid": short_id,
        "share_url": share_url,
    }
    if video_urls:
        base_result.update({
            "media_type": "video",
            "video_url": video_urls[0],
            "video_urls": video_urls,
            "images": [],
        })
        return base_result
    base_result.update({
        "media_type": "images",
        "video_url": "",
        "video_urls": [],
        "images": images,
    })
    return base_result


def _sph_public_resolve(url):
    short_id = sph_short_id(url)
    if not short_id:
        raise ValueError("无法从链接中识别视频号短码")
    if not NODE or not SPH_SIGN_JS.is_file():
        raise RuntimeError("未找到 Node.js 或视频号签名脚本，无法使用公开解析接口")
    content_id = short_id + "##1"
    try:
        proc = subprocess.run(
            [NODE, str(SPH_SIGN_JS), content_id],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
            env=tool_env(), creationflags=CREATE_NO_WINDOW,
        )
    except Exception as exc:
        raise RuntimeError("视频号签名进程启动失败：%s" % exc)
    if proc.returncode != 0:
        raise RuntimeError("视频号签名生成失败：" + (_extract_error(proc.stderr) or "未知错误"))
    sign = _decode(proc.stdout).strip()
    if not sign:
        raise RuntimeError("视频号签名生成结果为空")

    try:
        resp = requests.get(
            "https://sph.miuistore.com/sph/public/quick",
            params={"id": content_id, "sign": sign, "_from": "", "title": ""},
            headers={"User-Agent": SPH_UA, "Referer": "https://sph.miuistore.com/"},
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as exc:
        logger.warning("sph public resolve request failed: %s", type(exc).__name__)
        raise RuntimeError("公开解析接口暂时无法连接")
    except Exception as exc:
        logger.warning("sph public resolve response failed: %s", type(exc).__name__)
        raise RuntimeError("公开解析接口返回异常")
    if data.get("error") != 0:
        message = str(data.get("message") or ("接口错误 %s" % data.get("error")))
        if data.get("error") == 78 or "频率受限" in message:
            raise SphRateLimited(message)
        raise RuntimeError(message)
    video_url = data.get("url")
    if not video_url:
        raise RuntimeError("公开解析接口没有返回视频地址")
    key_raw = data.get("_data") or ""
    try:
        key = base64.b64decode(key_raw) if key_raw else b""
    except Exception:
        key = b""
    media = data.get("media") or {}
    return {
        "resolver": "public",
        "media_type": "video",
        "video_url": video_url,
        "video_urls": [video_url],
        "images": [],
        "title": media.get("title") or "",
        "uploader": "",
        "duration": 0,
        "thumbnail": "",
        "file_size": int(media.get("file_size") or 0),
        "xor_key": key,
        "sid": short_id,
        "share_url": "https://weixin.qq.com/sph/" + short_id,
    }


def _sph_info_payload(url, short_id, resolved, meta):
    media_type = resolved.get("media_type") or "video"
    raw_images = resolved.get("images") or []
    images = [
        {"index": index, "url": image_url}
        for index, image_url in enumerate(raw_images, 1)
        if isinstance(image_url, str) and image_url
    ]
    title = (meta.get("description") or "").strip() or resolved.get("title") or (
        "视频号视频" if media_type == "video" else "视频号图文"
    )
    uploader = resolved.get("uploader") or meta.get("author") or ""
    thumbnail = _https_url(meta.get("cover") or resolved.get("thumbnail") or "")
    return {
        "source": "sph",
        "platform": "视频号",
        "title": title,
        "caption": make_caption(None, meta.get("description") or resolved.get("title")),
        "uploader": uploader,
        "duration": resolved.get("duration") or 0,
        "thumbnail": thumbnail,
        "media_type": media_type,
        "images": images,
        "image_count": len(images),
        "is_playlist": False,
        "playlist_count": 0,
        "parts": [],
        "current_page": 0,
        "original_url": url,
        "canonical_url": "https://weixin.qq.com/sph/" + short_id,
        "resolver": resolved.get("resolver") or "",
    }


def _sph_collect_errors(errors):
    text = "；".join([e for e in errors if e])
    if not text:
        text = "未知错误"
    return text + "。请稍后重试，或点击下方「视频号登录（元宝，备用）」的「扫码登录」后再试。"


def sph_info(url):
    short_id = sph_short_id(url)
    if not short_id:
        raise ValueError("请使用 weixin.qq.com/sph/ 形式的视频号分享链接")
    meta = {}
    try:
        meta = sph_public_meta(short_id)
    except Exception as exc:
        logger.info("sph preview meta failed: %s", exc)
    errors = []
    cookie, _ = sph_load_cookie()
    if cookie:
        try:
            resolved = sph_official_resolve(url, cookie)
            return _sph_info_payload(url, short_id, resolved, meta)
        except SphLoginExpired as exc:
            errors.append(str(exc))
        except Exception as exc:
            errors.append(str(exc))
    try:
        resolved = _sph_wxxz_resolve(url)
        return _sph_info_payload(url, short_id, resolved, meta)
    except SphRateLimited as exc:
        errors.append("公共解析站限流（%s）" % exc)
    except Exception as exc:
        errors.append(str(exc))
    try:
        resolved = _sph_public_resolve(url)
        return _sph_info_payload(url, short_id, resolved, meta)
    except SphRateLimited as exc:
        errors.append("备用解析接口限流（%s）" % exc)
    except Exception as exc:
        errors.append(str(exc))
    raise RuntimeError("视频号解析失败：" + _sph_collect_errors(errors))


def sph_resolve_for_download(url):
    short_id = sph_short_id(url)
    if not short_id:
        raise ValueError("无法从链接中识别视频号短码")
    errors = []
    cookie, _ = sph_load_cookie()
    if cookie:
        try:
            return sph_official_resolve(url, cookie)
        except SphLoginExpired as exc:
            errors.append(str(exc))
        except Exception as exc:
            errors.append(str(exc))
    try:
        return _sph_wxxz_resolve(url)
    except SphRateLimited as exc:
        errors.append("公共解析站限流（%s）" % exc)
    except Exception as exc:
        errors.append(str(exc))
    try:
        return _sph_public_resolve(url)
    except SphRateLimited as exc:
        errors.append("备用解析接口限流（%s）" % exc)
    except Exception as exc:
        errors.append(str(exc))
    raise RuntimeError("视频号解析失败：" + _sph_collect_errors(errors))


def run_sph_task(task, url, quality, save_dir, selected_images=None):
    resolved = sph_resolve_for_download(url)
    short_id = sph_short_id(url) or ""
    meta = {}
    try:
        meta = sph_public_meta(short_id)
    except Exception:
        pass
    title_text = (meta.get("description") or "").strip() or resolved.get("title") or "视频号视频"
    title = sanitize_filename(title_text)
    resolver = resolved.get("resolver")
    if resolver == "yuanbao":
        resolver_label = "元宝登录态"
    elif resolver == "wxxz":
        resolver_label = "公共解析站（免登录）"
    else:
        resolver_label = "备用公开接口"
    task.log("视频号解析方式：%s" % resolver_label)
    headers = {"User-Agent": UA, "Referer": SPH_PREVIEW_HOST + "/"}

    _verify_media_type(task, resolved.get("media_type"), selected_images)
    if resolved.get("media_type") == "images":
        images = resolved.get("images") or []
        task.update(title=title_text, item_total=len(images), item_index=0, current="")
        task.log("识别为视频号图文：%d 张图片" % len(images))
        _run_images_task(
            task, images, title_text, save_dir,
            headers=headers, selected_indices=selected_images,
        )
        return

    audio_only = quality == "audio"
    if audio_only and not FFMPEG:
        raise RuntimeError("未找到 ffmpeg，无法提取音频")
    task.update(title=title_text, item_total=1, item_index=1, current=title)
    if quality not in ("best", "audio"):
        task.log("视频号只提供平台默认清晰度，将下载当前可用版本")

    out_dir = Path(save_dir)
    xor_key = resolved.get("xor_key") or None
    expected = int(resolved.get("file_size") or 0)
    candidates = resolved.get("video_urls") or [resolved.get("video_url")]
    candidates = [candidate for candidate in candidates if candidate]

    last_error = None
    if audio_only:
        temp = out_dir / (".tmp_%s_sph.mp4" % task.id)
        final = unique_path(out_dir / (title + ".mp3"))
        try:
            ok = False
            for candidate in candidates:
                try:
                    _stream_to_file(
                        task, candidate, temp, expected, 0, 88, title,
                        headers=headers, xor_key=xor_key,
                    )
                    ok = True
                    break
                except Cancelled:
                    raise
                except Exception as exc:
                    last_error = exc
                    task.log("下载线路失败，尝试下一条：%s" % exc)
            if not ok:
                raise RuntimeError("视频号下载失败：%s" % (last_error or "没有可用下载线路"))
            task.update(phase="提取音频…")
            _extract_audio(temp, final, task)
            _clean_task_file(temp)
        except Cancelled:
            _clean_task_file(temp)
            raise
        except Exception:
            _clean_task_file(temp)
            raise
    else:
        final = unique_path(out_dir / (title + ".mp4"))
        ok = False
        for candidate in candidates:
            try:
                _stream_to_file(
                    task, candidate, final, expected, 0, 100, title,
                    headers=headers, xor_key=xor_key,
                )
                ok = True
                break
            except Cancelled:
                raise
            except Exception as exc:
                last_error = exc
                task.log("下载线路失败，尝试下一条：%s" % exc)
        if not ok:
            raise RuntimeError("视频号下载失败：%s" % (last_error or "没有可用下载线路"))

    task.files.append(str(final))
    task.update(percent=100, phase="收尾中…", speed="", eta="")
    task.log("已保存：%s" % final)


# ---------------------------------------------------------------------------
# Douyin public share pages (videos and image posts)
# ---------------------------------------------------------------------------

DOUYIN_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)
DOUYIN_NOTE_RE = re.compile(r"/(?:share/)?note/(\d+)")
DOUYIN_VIDEO_RE = re.compile(r"/(?:share/)?video/(\d+)")


def is_douyin_host(url):
    host = (urlparse(url).hostname or "").lower()
    return host in ("douyin.com", "iesdouyin.com") or host.endswith((".douyin.com", ".iesdouyin.com"))


def _normalize_douyin_web_url(url):
    """Pin a desktop overlay to one work before preview, download or fallback."""
    parsed = urlparse(url)
    if parsed.hostname not in ("www.douyin.com", "douyin.com", "v.douyin.com"):
        return url
    # Chinese share text can follow a link with no intervening space.
    url = re.split(r"[，。；！？、）》】」』]", url, maxsplit=1)[0]
    if parsed.hostname == "v.douyin.com":
        return re.sub(r"^(https?://v\.douyin\.com/[a-z0-9_-]+/?)[\u3400-\u9fff].*$",
                      r"\1", url, flags=re.I)
    parsed = urlparse(url)
    if DOUYIN_NOTE_RE.search(parsed.path) or DOUYIN_VIDEO_RE.search(parsed.path):
        return url
    ids = parse_qs(parsed.query, keep_blank_values=True).get("modal_id")
    if ids is None and parsed.path.rstrip("/") != "/jingxuan":
        return url
    # Treat IDs as strings. Douyin work IDs exceed JavaScript's safe integer range.
    if not ids or len(set(ids)) != 1 or not re.fullmatch(r"[1-9][0-9]{14,19}", ids[0]):
        raise ValueError("请先在抖音网页中点开具体作品，再复制带 modal_id 的完整网址。")
    return "https://www.douyin.com/video/" + ids[0]


def _douyin_resolve_short(url):
    """Follow a v.douyin.com short link and return (kind, id, final_url)."""
    last_url = url
    headers = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    try:
        session = requests.Session()
        session.headers.update(headers)
        resp = session.get(url, timeout=20, allow_redirects=True)
        last_url = resp.url
        candidates = [resp.url]
        for item in resp.history:
            location = item.headers.get("Location")
            if location:
                candidates.append(location)
        for candidate in candidates:
            match = DOUYIN_NOTE_RE.search(candidate or "")
            if match:
                return "note", match.group(1), last_url
        for candidate in candidates:
            match = DOUYIN_VIDEO_RE.search(candidate or "")
            if match:
                return "video", match.group(1), last_url
    except Exception as exc:
        logger.info("douyin short link resolution failed: %s", type(exc).__name__)
    return "", "", last_url


def _douyin_router_data(kind, work_id):
    page_url = "https://www.iesdouyin.com/share/%s/%s/" % (kind, work_id)
    headers = {
        "User-Agent": DOUYIN_MOBILE_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    resp = requests.get(page_url, headers=headers, timeout=25)
    resp.raise_for_status()
    html = resp.content.decode("utf-8", "replace")
    pos = html.find("window._ROUTER_DATA")
    if pos < 0:
        raise RuntimeError("抖音作品页没有返回解析数据（可能已删除或受限）")
    brace = html.find("{", pos)
    if brace < 0:
        raise RuntimeError("抖音作品页解析数据格式异常")
    try:
        data, _ = json.JSONDecoder().raw_decode(html[brace:])
    except Exception:
        raise RuntimeError("抖音作品页解析数据无法识别")
    return data


def _douyin_find_item(node, work_id):
    target = str(work_id)

    def walk(value):
        if isinstance(value, dict):
            if (
                "aweme_id" in value
                and str(value.get("aweme_id")) == target
                and ("images" in value or "video" in value)
            ):
                return value
            for child in value.values():
                found = walk(child)
                if found is not None:
                    return found
        elif isinstance(value, list):
            for child in value:
                found = walk(child)
                if found is not None:
                    return found
        return None

    return walk(node)


class DouyinRestricted(RuntimeError):
    """The work is private or unavailable."""


def _douyin_check_visibility(item):
    # A disabled save button does not describe public playback availability.
    for data in (item, item.get("status")):
        if not isinstance(data, dict):
            continue
        for key in ("is_private", "private_status", "is_delete", "is_deleted"):
            if str(data.get(key, "")).strip().lower() not in ("", "none", "false", "0"):
                raise DouyinRestricted("该抖音作品未公开或已删除。")


def _douyin_marked(url):
    """Reject known watermark routes/templates. An unmarked URL is not a pixel check."""
    parts = urlparse(url)
    path = unquote(parts.path).lower()
    if re.search(r"(?:^|[/~_.-])(?:playwm|watermark|tplv-dy-water\w*|wm)(?:[/~_.-]|$)", path):
        return True
    for key, values in parse_qs(parts.query, keep_blank_values=True).items():
        if key.lower() in {"watermark", "water_mark", "wm", "logo_name", "with_watermark", "is_watermark"}:
            if any(v.lower() not in ("0", "false", "none") for v in values):
                return True
    return False


def _douyin_check_response(response):
    if any(_douyin_marked(r.url) for r in [*response.history, response]):
        raise RuntimeError("通道 B 返回了带水印的地址，已停止保存。")


def _douyin_image_source(image):
    # Use display images only, never the separate download_url_list.
    urls = image.get("url_list") if isinstance(image, dict) else [image]
    for url in urls or []:
        if isinstance(url, str) and url.startswith(("https://", "http://")) and not _douyin_marked(url):
            return _https_url(url)
    return ""


def _douyin_image_urls(item):
    _douyin_check_visibility(item)
    urls = []
    for index, image in enumerate(item.get("images") or [], 1):
        chosen = _douyin_image_source(image)
        if not chosen:
            raise RuntimeError("通道 B 未找到第 %d 张图片的无水印来源，已停止解析。" % index)
        urls.append(chosen)
    return urls


def _douyin_cover(item, images):
    video = item.get("video") or {}
    cover = _douyin_image_source(video.get("cover")) if isinstance(video, dict) else ""
    return cover or (images[0] if images else "")


def _douyin_video_urls(item):
    """Choose public playback only. The share page's play_addr can itself point at playwm."""
    _douyin_check_visibility(item)
    video = item.get("video") or {}
    urls = []
    for key in ("play_addr", "play_addr_h264", "play_addr_bytevc1"):
        for url in _douyin_play_urls(video.get(key)):
            if url not in urls:
                urls.append(url)
    return urls


def _douyin_play_urls(play):
    if not isinstance(play, dict):
        return []
    urls = []
    video_id = play.get("uri") or ""
    for url in play.get("url_list") or []:
        if not isinstance(url, str) or not url.startswith("https://"):
            continue
        parsed = urlparse(url)
        host = parsed.hostname or ""
        if host == "aweme.snssdk.com" and parsed.path.rstrip("/") in ("/aweme/v1/playwm", "/aweme/v1/play"):
            if not video_id:
                video_id = parse_qs(parsed.query).get("video_id", [""])[0]
        elif host.endswith((".douyinvod.com", ".douyin.com", ".iesdouyin.com")) and not _douyin_marked(url):
            if url not in urls:
                urls.append(url)
    if isinstance(video_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", video_id):
        urls.insert(0, "https://aweme.snssdk.com/aweme/v1/play/?video_id=%s&ratio=720p&line=0" % video_id)
    return urls


def _douyin_media_headers():
    return {"User-Agent": DOUYIN_MOBILE_UA, "Referer": "https://www.iesdouyin.com/"}


def douyin_share_info(url, for_download=False):
    """Resolve the work afresh when downloading. Keep media URLs out of the UI."""
    if not is_douyin_host(url):
        return None
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    for kind, pattern in (("note", DOUYIN_NOTE_RE), ("video", DOUYIN_VIDEO_RE)):
        match = pattern.search(parsed.path)
        if match:
            work_id = match.group(1)
            break
    else:
        if host != "v.douyin.com":
            return None
        kind, work_id, _ = _douyin_resolve_short(url)
        if not work_id:
            raise RuntimeError("抖音短链未跳转到作品页。请重新复制分享链接，或粘贴带 /note/ 或 /video/ 的作品地址。")

    data = _douyin_router_data(kind, work_id)
    item = _douyin_find_item(data, work_id)
    if not item:
        raise RuntimeError("没有在抖音作品页找到作品数据（可能已删除或链接失效）")
    images = _douyin_image_urls(item)
    if not images and kind == "note":
        raise RuntimeError("抖音图文分享页没有返回图片。")
    if images:
        kind = "note"
    else:
        urls = _douyin_video_urls(item)
        if not urls:
            raise RuntimeError("通道 B 未找到可用的抖音公开播放源，已停止解析。")

    desc = str(item.get("desc") or "").strip()
    duration_s = 0 if images else float(item["video"].get("duration") or 0) / 1000
    author = item.get("author") or {}
    info = {
        "source": "douyin",
        "platform": "抖音",
        "title": desc or ("抖音图文" if images else "抖音视频"),
        "caption": desc,
        "uploader": author.get("nickname") or "",
        "duration": round(duration_s),
        "thumbnail": _douyin_cover(item, images),
        "media_type": "images" if images else "video",
        "images": [
            {"index": index, "url": image_url}
            for index, image_url in enumerate(images, 1)
        ],
        "image_count": len(images),
        "is_playlist": False,
        "playlist_count": 0,
        "parts": [],
        "current_page": 0,
        "original_url": url,
        "canonical_url": "https://www.douyin.com/%s/%s" % (kind, work_id),
        "resolver": "douyin-%s-ssr" % kind,
    }
    if for_download and not images:
        info["video_urls"] = urls
        info["source_duration"] = duration_s
    elif not images:
        try:
            still = still_media.detect(urls, _douyin_media_headers(), duration_s, FFMPEG,
                                       check_response=_douyin_check_response)
            if still:
                info["still_frame"] = still
        except still_media.PreviewUnavailable:
            info["preview_unavailable"] = True
    return info


def run_douyin_note_task(task, save_dir, info, selected_images=None):
    images = info.get("images") or []
    headers = {"User-Agent": DOUYIN_MOBILE_UA, "Referer": "https://www.douyin.com/"}
    task.log("通道 B · 已识别抖音图文，共 %d 张图片" % len(images))
    _run_images_task(
        task, images, info.get("title") or "抖音图文", save_dir,
        headers=headers, selected_indices=selected_images, douyin=True,
    )


def run_douyin_video_task(task, info, quality, save_dir, save_as="default"):
    audio_only = save_as == "audio" or (save_as == "default" and quality == "audio")
    image_only = save_as == "image"
    if audio_only and not FFMPEG:
        raise RuntimeError("未找到 ffmpeg，无法提取音频")
    title = sanitize_filename(info["title"])
    task.update(title=info["title"], item_total=1, item_index=1, current=title, phase="下载中…")
    task.log("通道 B · 正在读取播放源，完成后只保存 PNG 截帧。" if image_only else
             "通道 B · 正在下载抖音公开播放源。")
    headers = _douyin_media_headers()
    temp = Path(save_dir) / (".tmp_%s_dy.mp4" % task.id)
    audio = temp.with_suffix(".mp3")
    picture = temp.with_suffix(".png")
    last_error = "通道 B 没有可用的公开播放源"
    try:
        for url in info["video_urls"]:
            if task.cancel_event.is_set():
                raise Cancelled()
            try:
                _stream_to_file(task, url, temp, 0, 0, 88 if audio_only or image_only else 99, title,
                                headers=headers, require_mp4=True)
                break
            except RuntimeError as exc:
                last_error = exc
        else:
            raise RuntimeError("抖音视频下载失败，请重新解析后再试。%s" % last_error)
        if task.cancel_event.is_set():
            raise Cancelled()
        src = temp
        if image_only:
            task.update(phase="正在核对画面并导出图片…", percent=90)
            still_media.write_png(temp, picture, FFMPEG, info.get("source_duration"))
            title += "（视频截帧）"
            src = picture
        elif audio_only:
            _extract_audio(temp, audio, task)
            src = audio
        if task.cancel_event.is_set():
            raise Cancelled()
        final = unique_path(Path(save_dir) / (title + src.suffix))
        src.rename(final)
        task.files.append(str(final))
        task.log("已保存：%s" % final)
    finally:
        _clean_task_file(temp)
        _clean_task_file(audio)
        _clean_task_file(picture)


# ---------------------------------------------------------------------------
# yt-dlp info
# ---------------------------------------------------------------------------

def ytdlp_info(url, cookies):
    if not YTDLP:
        raise RuntimeError("未找到 yt-dlp，无法解析该链接")
    cmd = [
        YTDLP, "--ignore-config", "--no-warnings", "--no-color",
        "--flat-playlist", "--dump-single-json", "--skip-download",
    ]
    cmd += ytdlp_options(url, cookies)
    cmd.append(url)
    try:
        proc = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180,
            env=tool_env(), creationflags=CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError("解析超时，请检查网络或稍后重试")
    if proc.returncode != 0:
        raise ytdlp_error(url, _extract_error(proc.stderr))
    try:
        data = json.loads(_decode(proc.stdout))
    except Exception:
        raise RuntimeError("解析结果无法识别")
    if not isinstance(data, dict):
        raise RuntimeError("解析结果为空")

    entries = data.get("entries")
    is_playlist = isinstance(entries, list) and (
        data.get("_type") in ("playlist", "multi_video") or data.get("playlist_count")
    )
    if is_playlist:
        valid = [e for e in entries if isinstance(e, dict)]
        count = data.get("playlist_count") or len(valid)
        title = data.get("title") or "播放列表"
        uploader = data.get("uploader") or data.get("channel") or ""
        thumb = data.get("thumbnail") or (valid[0].get("thumbnail") if valid else "") or ""
        duration = 0
    else:
        count = 0
        title = data.get("title") or "未命名视频"
        uploader = data.get("uploader") or data.get("channel") or ""
        thumb = data.get("thumbnail") or ""
        duration = data.get("duration") or 0
    if thumb.startswith("http://"):
        thumb = "https://" + thumb[len("http://"):]
    extractor = data.get("extractor_key") or data.get("extractor") or ""
    return {
        "source": "yt-dlp",
        "platform": platform_label(extractor),
        "title": title,
        "caption": make_caption(data.get("title"), data.get("description")),
        "uploader": uploader,
        "duration": duration,
        "thumbnail": thumb,
        "media_type": "video",
        "images": [],
        "image_count": 0,
        "is_playlist": bool(is_playlist),
        "playlist_count": count,
        "parts": [],
        "current_page": 0,
        "original_url": url,
        "canonical_url": url,
        "extractor": extractor,
    }


def build_info(url, cookies):
    url = extract_url(url)
    if not url:
        raise ValueError("没有识别到有效的视频链接")
    if is_kuaishou_host(url):
        return kuaishou_info(url)
    if is_sph_url(url):
        return sph_info(url)
    if is_douyin_host(url):
        info = douyin_share_info(url)
        if not info:
            raise RuntimeError("通道 B 无法识别该抖音链接，请复制作品链接后重新解析。")
        return info
    if is_bilibili_host(url):
        try:
            info = bilibili_info(url)
            if info:
                return info
        except Exception as exc:
            logger.info("Bilibili special info failed: %s", exc)
    return ytdlp_info(url, cookies)


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------

class Task:
    def __init__(self, url, quality, cookies, save_dir, parts, current_only, selected_images=None):
        self.id = uuid.uuid4().hex[:12]
        self.url = url
        self.quality = quality
        self.cookies = cookies
        self.save_dir = str(save_dir)
        self.parts = parts
        self.current_only = current_only
        self.selected_images = selected_images
        self.expected_media_type = None
        self.lock = threading.RLock()
        self.state = "queued"
        self.phase = "准备中"
        self.percent = 0.0
        self.speed = ""
        self.eta = ""
        self.current = ""
        self.item_index = 0
        self.item_total = 1
        self.title = ""
        self.logs = []
        self.error = ""
        self.verification = None
        self.error_lines = []
        self.files = []
        self.created_at = time.time()
        self.finished_at = None
        self.cancel_event = threading.Event()
        self.proc = None

    def log(self, message):
        message = _clean_text(str(message or ""))
        if not message:
            return
        with self.lock:
            self.logs.append("[%s] %s" % (time.strftime("%H:%M:%S"), message))
            if len(self.logs) > 400:
                self.logs = self.logs[-400:]

    def update(self, **kwargs):
        with self.lock:
            for key, value in kwargs.items():
                setattr(self, key, value)

    def snapshot(self):
        with self.lock:
            end = self.finished_at or time.time()
            return {
                "id": self.id,
                "state": self.state,
                "phase": self.phase,
                "percent": round(max(0.0, min(100.0, float(self.percent or 0.0))), 1),
                "speed": self.speed or "",
                "eta": self.eta or "",
                "current": self.current or "",
                "item_index": self.item_index,
                "item_total": self.item_total,
                "title": self.title or "",
                "logs": list(self.logs),
                "error": self.error or "",
                "verification": self.verification,
                "files": list(self.files),
                "save_dir": self.save_dir,
                "elapsed": round(max(0.0, end - self.created_at), 1),
                "finished": self.state in ("done", "partial", "error", "canceled"),
            }


def _clean_task_file(path):
    try:
        p = Path(path)
        if p.exists():
            p.unlink()
    except Exception:
        pass


def _stream_to_file(task, url, target, expected, base_pct, span_pct, label,
                    headers=None, xor_key=None, require_mp4=False):
    """Download url to target. Returns number of bytes written."""
    target = Path(target)
    tmp = target.with_name(target.name + ".part")
    request_headers = headers or HEADERS_BILI
    key = xor_key or b""
    for attempt in range(2):
        downloaded = 0
        try:
            started = time.time()
            with requests.get(
                url, headers=request_headers, stream=True, timeout=(15, 60)
            ) as resp:
                resp.raise_for_status()
                if require_mp4:
                    _douyin_check_response(resp)
                if require_mp4 and resp.status_code != 200:
                    raise RuntimeError("分享页未返回完整视频")
                total = int(resp.headers.get("Content-Length") or expected or 0)
                with open(str(tmp), "wb") as fh:
                    for chunk in resp.iter_content(chunk_size=256 * 1024):
                        if task.cancel_event.is_set():
                            raise Cancelled()
                        if not chunk:
                            continue
                        if key and downloaded < len(key):
                            count = min(len(key) - downloaded, len(chunk))
                            prefix = bytes(
                                chunk[i] ^ key[downloaded + i]
                                for i in range(count)
                            )
                            chunk = prefix + chunk[count:]
                        fh.write(chunk)
                        downloaded += len(chunk)
                        elapsed = max(time.time() - started, 0.001)
                        speed = downloaded / elapsed
                        if total:
                            frac = min(downloaded / float(total), 1.0)
                            task.update(
                                percent=base_pct + frac * span_pct,
                                speed=fmt_speed(speed),
                                eta=fmt_eta((total - downloaded) / speed if speed > 0 else None),
                                current=label,
                            )
            if not downloaded:
                raise RuntimeError("下载内容为空")
            if total and downloaded != total:
                raise RuntimeError("文件不完整（%d/%d 字节）" % (downloaded, total))
            if require_mp4:
                with tmp.open("rb") as fh:
                    if downloaded < 32 or fh.read(8)[4:] != b"ftyp":
                        raise RuntimeError("分享页返回的文件不是有效的 MP4 视频")
            tmp.replace(target)
            return downloaded
        except Cancelled:
            _clean_task_file(tmp)
            raise
        except Exception as exc:
            _clean_task_file(tmp)
            if task.cancel_event.is_set():
                raise Cancelled()
            message = str(exc)
            if require_mp4 and isinstance(exc, requests.RequestException):
                message = "视频请求失败（%s）" % type(exc).__name__
            if attempt == 0:
                task.log("下载中断，1 秒后重试：%s" % message)
                time.sleep(1.0)
                continue
            raise RuntimeError(message) from None
    raise RuntimeError("下载失败")


def _extract_audio(src, dst, task):
    if not FFMPEG:
        raise RuntimeError("未找到 ffmpeg，无法提取音频")
    task.update(phase="提取音频…")
    cmd = [
        FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(src), "-vn", "-c:a", "libmp3lame", "-q:a", "2", str(dst),
    ]
    proc = subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=1800,
        env=tool_env(), creationflags=CREATE_NO_WINDOW,
    )
    if proc.returncode != 0:
        raise RuntimeError("ffmpeg 提取音频失败：" + _extract_error(proc.stderr))


def _image_extension(url, content_type):
    mapping = {
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/png": ".png",
        "image/webp": ".webp",
        "image/gif": ".gif",
        "image/bmp": ".bmp",
        "image/avif": ".avif",
        "image/heic": ".heic",
        "image/heif": ".heif",
    }
    ctype = (content_type or "").split(";")[0].strip().lower()
    if ctype in mapping:
        return mapping[ctype]
    suffix = Path(urlparse(url).path).suffix.lower()
    if suffix in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif", ".heic", ".heif"):
        return suffix
    return ".jpg"


def _run_images_task(task, image_urls, title_text, save_dir, headers=None, selected_indices=None, *, douyin=False):
    entries = []
    seen_urls = set()
    for position, item in enumerate(image_urls or [], 1):
        if isinstance(item, dict):
            url = item.get("url") or item.get("resource_url") or ""
            image_index = item.get("index") or position
        else:
            url = item if isinstance(item, str) else ""
            image_index = position
        try:
            image_index = int(image_index)
        except Exception:
            image_index = position
        if isinstance(url, str) and url and (douyin or selected_indices is not None or url not in seen_urls):
            seen_urls.add(url)
            entries.append({"index": image_index, "url": url})
    if not entries:
        raise RuntimeError("没有找到可下载的图片")

    total_available = len(entries)
    if selected_indices is not None:
        wanted = set(selected_indices)
        entries = [entry for entry in entries if entry["index"] in wanted]
        if not wanted or len(entries) != len(wanted) or {e["index"] for e in entries} != wanted:
            raise SelectionChanged("图集已变化，请重新解析后选择图片。")

    folder_name = sanitize_filename(title_text or "图片", limit=80)
    parent = Path(save_dir)
    parent.mkdir(parents=True, exist_ok=True)
    out_dir = unique_path(parent / folder_name)
    out_dir.mkdir(parents=True, exist_ok=True)
    selected_count = len(entries)
    task.update(
        title=title_text or folder_name,
        item_total=selected_count,
        item_index=0,
        phase="下载图片中…",
    )
    if selected_count != total_available:
        task.log("共选择 %d / %d 张图片，保存目录：%s" % (selected_count, total_available, out_dir))
    else:
        task.log("共 %d 张图片，保存目录：%s" % (selected_count, out_dir))

    saved = 0
    failures = []
    request_headers = headers or {"User-Agent": UA}
    for position, entry in enumerate(entries, 1):
        if task.cancel_event.is_set():
            raise Cancelled()
        image_index = entry["index"]
        url = entry["url"]
        task.update(
            item_index=position,
            current="图片 %d/%d" % (position, selected_count),
            phase="下载图片（%d/%d）" % (position, selected_count),
        )
        ok = False
        last_error = None
        for attempt in range(2):
            temp_path = None
            try:
                with requests.get(
                    url, headers=request_headers, stream=True, timeout=(15, 60)
                ) as resp:
                    resp.raise_for_status()
                    if douyin:
                        _douyin_check_response(resp)
                    ctype = (resp.headers.get("Content-Type") or "").lower()
                    if "text/html" in ctype or "application/json" in ctype:
                        raise RuntimeError("服务器返回的不是图片")
                    ext = _image_extension(url, ctype)
                    final = unique_path(out_dir / ("%02d%s" % (image_index, ext)))
                    temp_path = final.with_name(final.name + ".part")
                    total = int(resp.headers.get("Content-Length") or 0)
                    done = 0
                    started = time.time()
                    with open(str(temp_path), "wb") as fh:
                        for chunk in resp.iter_content(chunk_size=128 * 1024):
                            if task.cancel_event.is_set():
                                raise Cancelled()
                            if not chunk:
                                continue
                            fh.write(chunk)
                            done += len(chunk)
                            if total:
                                base = saved * 100.0 / selected_count
                                span = 100.0 / selected_count
                                speed = done / max(time.time() - started, 0.001)
                                task.update(
                                    percent=base + min(done / float(total), 1.0) * span,
                                    speed=fmt_speed(speed),
                                    eta=fmt_eta((total - done) / speed if speed > 0 else None),
                                )
                    if not done:
                        raise RuntimeError("图片内容为空")
                    if total and done != total:
                        raise RuntimeError("文件不完整（%d/%d 字节）" % (done, total))
                    temp_path.replace(final)
                    task.files.append(str(final))
                    task.log("已保存图片 %d/%d（序号 %02d）：%s" % (
                        position, selected_count, image_index, final.name
                    ))
                    saved += 1
                    ok = True
                    break
            except Cancelled:
                if temp_path:
                    _clean_task_file(temp_path)
                raise
            except Exception as exc:
                if temp_path:
                    _clean_task_file(temp_path)
                last_error = exc
                if attempt == 0:
                    task.log("图片 %d 下载失败，重试：%s" % (image_index, exc))
                    time.sleep(0.8)
        if not ok:
            failures.append("%d: %s" % (image_index, last_error))
            task.log("图片 %d 下载失败：%s" % (image_index, last_error))
        task.update(percent=saved * 100.0 / selected_count, speed="", eta="")

    if saved == 0:
        raise RuntimeError("图片全部下载失败：" + "；".join(failures[:3]))
    if failures:
        missing = "、".join(f.split(":", 1)[0] for f in failures)
        raise PartialDownload("已保存 %d/%d 张，失败序号 %s" % (saved, selected_count, missing))
    task.update(percent=100, phase="收尾中…", speed="", eta="", current="")
    task.log("完成：共保存 %d 张图片到 %s" % (saved, out_dir))


def run_bilibili_task(task, url, quality, selected_parts, save_dir):
    ref = parse_bili_ref(url)
    if not ref:
        raise RuntimeError("不是可识别的 B 站视频链接")
    data = bilibili_view(ref.get("bvid"), ref.get("aid"))
    pages = data.get("pages") or []
    if not pages:
        raise RuntimeError("未找到分P信息")

    wanted = set(selected_parts or [])
    if not wanted and ref.get("p"):
        wanted.add(int(ref["p"]))
    chosen = [p for p in pages if int(p.get("page") or 0) in wanted] if wanted else pages
    if wanted and {int(p["page"]) for p in chosen} != wanted:
        raise SelectionChanged("分P已变化，请重新解析后选择。")

    total = len(chosen)
    title = sanitize_filename(data.get("title") or "video")
    task.update(title=data.get("title") or "", item_total=total)
    if total > 1:
        out_dir = Path(save_dir) / title
        out_dir.mkdir(parents=True, exist_ok=True)
    else:
        out_dir = Path(save_dir)

    qn = {"best": 80, "1080": 80, "720": 64, "480": 32, "360": 16, "audio": 80}.get(quality, 80)
    audio_only = quality == "audio"
    if audio_only and not FFMPEG:
        raise RuntimeError("未找到 ffmpeg，无法提取音频")

    task.log("B站专用接口：%s，共 %d 个分P，准备下载 %d 个" % (title, len(pages), total))
    task.log("保存目录：%s" % save_dir)

    for number, page in enumerate(chosen, 1):
        if task.cancel_event.is_set():
            raise Cancelled()
        page_no = int(page.get("page") or number)
        part_title = page.get("part") or ("P%d" % page_no)
        cid = page.get("cid")
        task.update(
            item_index=number,
            phase="下载中（%d/%d）" % (number, total),
            current=part_title,
        )
        task.log("开始 P%02d %s" % (page_no, part_title))
        info = _bili_playurl(
            data.get("bvid") or ref.get("bvid"), ref.get("aid"), cid, qn
        )
        actual_q = info.get("quality")
        task.log("接口返回画质：%s" % QN_LABEL.get(actual_q, str(actual_q)))
        durl = info.get("durl") or []
        if not durl:
            raise RuntimeError("B站未返回可下载地址（可能受版权、地区或清晰度限制）")
        item = durl[0]
        video_url = item.get("url")
        expected = int(item.get("size") or 0)
        if not video_url:
            raise RuntimeError("B站返回的下载地址为空")

        if total > 1:
            base_name = "%02d_%s" % (page_no, sanitize_filename(part_title))
        elif len(pages) > 1:
            base_name = "%s - %02d %s" % (title, page_no, sanitize_filename(part_title))
        else:
            base_name = title

        base_pct = (number - 1) * 100.0 / total
        span_pct = 100.0 / total
        if audio_only:
            final = unique_path(out_dir / (base_name + ".mp3"))
            temp_video = out_dir / (".tmp_%s_%02d.mp4" % (task.id, page_no))
            try:
                _stream_to_file(
                    task, video_url, temp_video, expected,
                    base_pct, span_pct * 0.88, part_title,
                )
                task.update(phase="提取音频（%d/%d）" % (number, total))
                _extract_audio(temp_video, final, task)
                _clean_task_file(temp_video)
            except Cancelled:
                _clean_task_file(temp_video)
                raise
            except Exception:
                _clean_task_file(temp_video)
                raise
        else:
            final = unique_path(out_dir / (base_name + ".mp4"))
            _stream_to_file(
                task, video_url, final, expected,
                base_pct, span_pct, part_title,
            )

        task.files.append(str(final))
        task.log("已保存：%s" % final)
        task.update(percent=base_pct + span_pct, phase="下载中（%d/%d）" % (number, total))
        task.update(speed="", eta="")

    task.update(phase="收尾中…")


def _loggable(line):
    if not line:
        return False
    if line.startswith("PROG|"):
        return False
    if line.startswith("[debug]"):
        return False
    return True


def run_generic_task(task, url, quality, cookies, selected_parts, save_dir, current_only):
    if not YTDLP:
        raise RuntimeError("未找到 yt-dlp")
    cmd = [
        YTDLP, "--ignore-config", "--newline", "--no-color", "--no-warnings",
        "--windows-filenames", "--progress",
        "--progress-template",
        "download:PROG|%(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s",
        "--merge-output-format", "mp4",
        "-P", str(save_dir),
        "-o", "playlist:%(playlist_title)s/%(playlist_index)02d - %(title)s [%(id)s].%(ext)s",
        "-o", "%(title)s [%(id)s].%(ext)s",
    ]
    if FFMPEG_DIR:
        cmd += ["--ffmpeg-location", FFMPEG_DIR]
    cmd += ytdlp_options(url, cookies)
    if quality == "audio":
        cmd += ["-f", "ba/b", "-x", "--audio-format", "mp3", "--audio-quality", "0"]
    else:
        cmd += ["-f", QUALITY_FORMATS.get(quality, QUALITY_FORMATS["best"])]
    if current_only:
        cmd.append("--no-playlist")
    if selected_parts and is_bilibili_host(url):
        cmd += ["--playlist-items", ",".join(str(x) for x in selected_parts)]

    target_url = url
    if is_bilibili_host(url):
        try:
            ref = parse_bili_ref(url)
            if ref and not selected_parts and ref.get("p"):
                if ref["p"] < 1:
                    raise SelectionChanged("分P序号无效，请重新解析后选择。")
                cmd += ["--playlist-items", str(ref["p"])]
            if ref and ref.get("bvid"):
                target_url = "https://www.bilibili.com/video/%s" % ref["bvid"]
            elif ref and ref.get("aid"):
                target_url = "https://www.bilibili.com/video/av%s" % ref["aid"]
        except SelectionChanged:
            raise
        except Exception:
            target_url = url
    cmd.append(target_url)

    task.log("通用下载器（yt-dlp）启动")
    task.update(percent=0, speed="", eta="", current="", state="running", phase="连接中…")
    env = tool_env()
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        bufsize=0, env=env, creationflags=CREATE_NO_WINDOW,
    )
    task.proc = proc
    item_index = 1
    item_total = 1
    failure = None
    try:
        while True:
            raw = proc.stdout.readline()
            if not raw:
                break
            line = _decode(raw).rstrip("\r\n")
            if not line:
                continue
            if line.startswith("PROG|"):
                pieces = line.split("|", 3)
                if len(pieces) >= 4:
                    pct_text = pieces[1].strip().rstrip("%")
                    try:
                        pct = float(pct_text)
                    except Exception:
                        pct = 0.0
                    overall = ((max(item_index, 1) - 1) + pct / 100.0) / max(item_total, 1) * 100.0
                    task.update(
                        percent=max(0.0, min(100.0, overall)),
                        speed=_clean_stat(pieces[2]),
                        eta=_clean_stat(pieces[3]),
                        state="running",
                        phase="下载中（%d/%d）" % (item_index, max(item_total, 1)),
                    )
                continue

            match = re.search(r"Downloading item (\d+) of (\d+)", line)
            if match:
                item_index = int(match.group(1))
                item_total = int(match.group(2))
                task.update(item_index=item_index, item_total=item_total)

            if "Destination:" in line:
                path_part = line.split("Destination:", 1)[1].strip()
                task.update(current=os.path.basename(path_part), phase="下载中（%d/%d）" % (item_index, max(item_total, 1)))
            elif 'Merging formats into "' in line:
                path_part = line.split('Merging formats into "', 1)[1].rsplit('"', 1)[0]
                task.update(current=os.path.basename(path_part), phase="合并音视频…")
                task.files.append(path_part)
            elif "has already been downloaded" in line:
                path_part = line.split("]", 1)[-1].strip()
                task.update(current=os.path.basename(path_part))
                task.files.append(path_part)
            elif line.startswith("[ExtractAudio]") or line.startswith("[Merger]"):
                task.update(phase="处理音视频…")

            if line.startswith("ERROR:"):
                failure = ytdlp_error(url, line.split("ERROR:", 1)[1].strip())
                task.error_lines.append(str(failure))
                line = "ERROR: " + str(failure)
            if _loggable(line):
                task.log(line)

        rc = proc.wait()
    finally:
        try:
            if proc.stdout:
                proc.stdout.close()
        except Exception:
            pass
        task.proc = None

    if task.cancel_event.is_set():
        raise Cancelled()
    if rc != 0:
        if failure is not None:
            raise failure
        raise RuntimeError(task.error_lines[-1] if task.error_lines else "yt-dlp 返回错误，请查看日志")

    task.update(phase="收尾中…")


def run_task(task, url, quality, cookies, selected_parts, save_dir, current_only,
             selected_images=None, save_as="default"):
    try:
        task.update(state="running", phase="解析中…", percent=0)
        task.log("开始任务")
        if is_douyin_host(url):
            info = douyin_share_info(url, for_download=True)
            _verify_media_type(task, (info or {}).get("media_type"), selected_images)
            if not info or (save_as != "default" and info["media_type"] != "video"):
                raise RuntimeError("无法重新确认原视频，请重新解析后选择保存内容。")
            if info["media_type"] == "images":
                run_douyin_note_task(task, save_dir, info, selected_images)
            else:
                run_douyin_video_task(task, info, quality, save_dir, save_as)
            if task.cancel_event.is_set():
                raise Cancelled()
            _finish_done(task)
            return
        if is_kuaishou_host(url):
            run_kuaishou_task(task, url, quality, save_dir, selected_images)
            if task.cancel_event.is_set():
                raise Cancelled()
            _finish_done(task)
            return
        if is_sph_url(url):
            run_sph_task(task, url, quality, save_dir, selected_images)
            if task.cancel_event.is_set():
                raise Cancelled()
            _finish_done(task)
            return
        use_bili_custom = is_bilibili_host(url) and cookies == "none"
        if use_bili_custom:
            ref = parse_bili_ref(url)
            if ref:
                try:
                    run_bilibili_task(task, url, quality, selected_parts, save_dir)
                    if task.cancel_event.is_set():
                        raise Cancelled()
                    _finish_done(task)
                    return
                except (Cancelled, SelectionChanged):
                    raise
                except Exception as exc:
                    if task.cancel_event.is_set():
                        raise Cancelled()
                    if task.files:
                        raise
                    task.log("B站专用接口失败：%s" % exc)
                    task.log("改用通用下载器重试…")
                    task.update(percent=0, speed="", eta="", current="", item_index=1, item_total=1)
        run_generic_task(task, url, quality, cookies, selected_parts, save_dir, current_only)
        if task.cancel_event.is_set():
            raise Cancelled()
        _finish_done(task)
    except PartialDownload as exc:
        task.update(state="partial", phase="部分完成", error=str(exc), speed="", eta="",
                    finished_at=time.time(), current="")
        task.log(str(exc))
    except Cancelled:
        task.update(
            state="canceled", phase="已取消", speed="", eta="", error="",
            finished_at=time.time(),
        )
        task.log("任务已取消")
    except Exception as exc:
        message = str(exc) or "未知错误"
        task.update(
            state="error", phase="下载失败", error=message, speed="", eta="",
            verification=getattr(exc, "verification", None),
            finished_at=time.time(),
        )
        task.log("失败：%s" % message)
        logger.exception("task %s failed", task.id)


def _finish_done(task):
    task.update(
        state="done", phase="已完成", percent=100, speed="", eta="",
        error="", finished_at=time.time(),
    )
    task.log("全部完成")


def has_active_tasks():
    with TASKS_LOCK:
        return any(t.state in ("queued", "running") for t in TASKS.values())


def _cleanup_tasks():
    now = time.time()
    with TASKS_LOCK:
        finished = [
            (tid, t) for tid, t in TASKS.items()
            if t.finished_at and now - t.finished_at > 2 * 3600
        ]
        for tid, _ in finished:
            TASKS.pop(tid, None)
        if len(TASKS) > 40:
            ordered = sorted(TASKS.values(), key=lambda t: t.created_at)
            for t in ordered[:-30]:
                if t.finished_at:
                    TASKS.pop(t.id, None)


def _selected_indices(values, name):
    if not isinstance(values, list):
        raise ValueError(name + "选择格式无效，请重新解析")
    indices = set()
    for value in values:
        if isinstance(value, str) and value.isdecimal():
            value = int(value)
        if type(value) is not int or value < 1:
            raise ValueError(name + "序号无效，请重新解析")
        indices.add(value)
    return sorted(indices)


def output_directory(payload):
    raw_dir = payload.get("save_dir") or load_config().get("save_dir")
    raw_dir = str(raw_dir).strip().strip('"')
    save_dir = Path(os.path.expandvars(os.path.expanduser(raw_dir)))
    if not save_dir.is_absolute():
        raise ValueError("保存目录必须是绝对路径")
    try:
        save_dir.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        raise ValueError("保存目录不可用：%s" % exc)
    return save_dir


def create_task(payload):
    url = extract_url(payload.get("url"))
    if not url:
        raise ValueError("没有识别到有效的视频链接")
    quality = payload.get("quality") or "best"
    if quality not in QUALITY_CHOICES:
        raise ValueError("不支持的画质选项")
    save_as = payload.get("save_as", "default")
    if save_as not in ("default", "image", "video", "audio") or (
            save_as != "default" and not is_douyin_host(url)):
        raise ValueError("不支持的保存方式，请重新解析链接")
    cookies = payload.get("cookies") or "none"
    if cookies not in COOKIE_CHOICES:
        cookies = "none"
    save_dir = output_directory(payload)

    parts = _selected_indices(payload.get("parts", []), "分P")
    current_only = bool(payload.get("current_only"))
    selected_images = None
    expected = payload.get("media_type")
    if payload.get("image_indices") is not None:
        selected_images = _selected_indices(payload["image_indices"], "图片")
        if not selected_images:
            raise ValueError("请至少选择一张图片")
        if (save_as != "default" or parts or expected not in (None, "images")
                or not (is_douyin_host(url) or is_kuaishou_host(url) or is_sph_url(url))):
            raise ValueError("图片选择与作品类型不符，请重新解析")
    elif expected == "images":
        raise ValueError("请先选择图片")

    task = Task(url, quality, cookies, save_dir, parts, current_only, selected_images)
    task.expected_media_type = expected if expected in ("images", "video") else None
    task.log("任务 %s 已创建" % task.id)
    with TASKS_LOCK:
        _cleanup_tasks()
        TASKS[task.id] = task
    changes = {"save_dir": str(save_dir)}
    if payload.get("temporary_browser") is not True:
        changes["cookies"] = cookies
    if selected_images is None:
        changes["quality"] = quality
    try:
        save_config(changes)
    except OSError:
        logger.exception("save config failed")
        task.log("设置未保存，请检查工具数据目录的写入权限。")
    logger.info("task %s: quality=%s cookies=%s parts=%s images=%s", task.id, quality, cookies, parts, selected_images)
    threading.Thread(
        target=run_task,
        args=(task, url, quality, cookies, parts, save_dir, current_only, selected_images, save_as),
        daemon=True,
    ).start()
    return task.id


def cancel_task(task_id):
    task = TASKS.get(task_id)
    if not task:
        raise ValueError("任务不存在")
    task.cancel_event.set()
    task.log("收到取消请求")
    proc = task.proc
    if proc and proc.poll() is None:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=10, creationflags=CREATE_NO_WINDOW,
            )
        except Exception as exc:
            task.log("结束下载进程失败：%s" % exc)
            try:
                proc.kill()
            except Exception:
                pass
    return True


# ---------------------------------------------------------------------------
# Folder helpers
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# WeChat Channels login helper (Yuanbao QR login in a dedicated Edge profile)
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------

WALLPAPER_PATH = DATA_DIR / "wallpaper.jpg"
MAX_IMAGE_BYTES = 16 * 1024 * 1024
WALL_LOCK = threading.Lock()
ASSET_LOCK = threading.Lock()
ASSET_CACHE = {}


def store_wallpaper(data):
    # The browser sends a resized JPEG with the source file metadata stripped.
    if not (data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9") and
            64 < len(data) <= MAX_IMAGE_BYTES):
        raise ValueError("壁纸文件无效，请重新选择图片")
    with WALL_LOCK:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = WALLPAPER_PATH.with_suffix(".tmp")
        try:
            tmp.write_bytes(data)
            os.replace(tmp, WALLPAPER_PATH)
        finally:
            tmp.unlink(missing_ok=True)
        save_config({"wallpaper": "custom"})


def make_caption(title, description):
    title = str(title or "").strip()
    text = str(description or "").strip()
    if not title or text == title or text.startswith(title + "\n"):
        return text
    return title + "\n\n" + text if text else title


def register_assets(info):
    """Bind the buttons to one parse result, independent of subsequent parses in other windows."""
    thumb = info.get("thumbnail") or ""
    if not thumb and info.get("images"):
        thumb = info["images"][0].get("url") or ""
    if not re.match(r"^https?://", thumb, re.I):
        thumb = ""
    info["thumbnail"] = thumb
    caption = str(info.get("caption") or "").strip()
    info["caption"] = caption
    key = uuid.uuid4().hex
    now = time.monotonic()
    with ASSET_LOCK:
        expired = [k for k, v in ASSET_CACHE.items() if v["expires"] <= now]
        for k in expired:
            del ASSET_CACHE[k]
        while len(ASSET_CACHE) >= 50:
            del ASSET_CACHE[next(iter(ASSET_CACHE))]
        ASSET_CACHE[key] = dict(expires=now + 3600, title=info.get("title"), source=info.get("source"),
                                caption=caption, thumbnail=thumb)
    info["asset_id"] = key


def cover_suffix(data):
    if data.startswith(b"\xff\xd8\xff") and data.rstrip().endswith(b"\xff\xd9"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n") and b"IEND" in data[-16:]:
        return ".png"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP" and len(data) >= int.from_bytes(data[4:8], "little") + 8:
        return ".webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if data[4:12] in (b"ftypavif", b"ftypavis"):
        return ".avif"
    raise ValueError("未取得有效的封面图片，请重新解析后再试")


def fetch_cover(asset):
    headers = {
        "bilibili": HEADERS_BILI,
        "douyin": _douyin_media_headers(),
        "kuaishou": {"User-Agent": KS_UA, "Referer": "https://www.kuaishou.com/"},
        "sph": {"User-Agent": UA, "Referer": SPH_PREVIEW_HOST + "/"},
    }.get(asset["source"], {"User-Agent": UA})
    data = bytearray()
    deadline = time.monotonic() + 35
    try:
        with requests.get(asset["thumbnail"], headers=headers, stream=True, timeout=(6, 12)) as res:
            res.raise_for_status()
            if asset["source"] == "douyin":
                _douyin_check_response(res)
            for chunk in res.iter_content(65536):
                if time.monotonic() > deadline:
                    raise ValueError("封面下载超时，请稍后重试")
                if len(data) + len(chunk) > MAX_IMAGE_BYTES:
                    raise ValueError("封面超过 16 MB，未保存")
                data.extend(chunk)
    except requests.RequestException:
        raise ValueError("无法下载封面，链接可能已失效，请重新解析后再试") from None
    return data, cover_suffix(data)


def save_asset(payload):
    with ASSET_LOCK:
        asset = ASSET_CACHE.get(str(payload.get("asset_id") or ""))
    if not asset or asset["expires"] <= time.monotonic():
        raise ValueError("解析结果已过期，请重新解析")
    kind = payload.get("kind")
    if kind == "caption":
        if not asset["caption"]:
            raise ValueError("作品没有提供文案")
        data = asset["caption"].encode("utf-8")
        suffix = " - 文案.txt"
    elif kind == "cover":
        if not asset["thumbnail"]:
            raise ValueError("作品没有提供封面")
        data, ext = fetch_cover(asset)
        suffix = " - 封面" + ext
    else:
        raise ValueError("请选择保存文案或封面")
    target = output_directory(payload) / (sanitize_filename(asset["title"], 72) + suffix)
    with ASSET_LOCK:
        path = unique_path(target)
        f = path.open("xb")
    try:
        with f:
            f.write(data)
    except OSError:
        path.unlink(missing_ok=True)
        raise
    return {"filename": path.name, "path": str(path)}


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


if __name__ == "__main__":
    serve("--no-browser" in sys.argv)
