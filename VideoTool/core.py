# -*- coding: utf-8 -*-
"""基础层：路径、配置、日志、常量、异常与通用工具。"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path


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


TASKS_LOCK = threading.RLock()


TASKS = {}


logger = logging.getLogger("video-downloader")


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


INVALID_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


RESERVED_WIN = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}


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


def _https_url(value):
    value = str(value or "").strip()
    if value.startswith("//"):
        return "https:" + value
    if value.startswith("http://"):
        return "https://" + value[len("http://"):]
    if value.startswith("https://"):
        return value
    return ""


def make_caption(title, description):
    title = str(title or "").strip()
    text = str(description or "").strip()
    if not title or text == title or text.startswith(title + "\n"):
        return text
    return title + "\n\n" + text if text else title
