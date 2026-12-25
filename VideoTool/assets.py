# -*- coding: utf-8 -*-
"""资产层：本地壁纸存储、解析结果登记、封面下载与文案/封面单独保存。"""
from __future__ import annotations

import os
import re
import threading
import time
import uuid

import requests

from core import (
    DATA_DIR, HEADERS_BILI, UA, sanitize_filename, save_config, unique_path
)
from platforms.douyin import _douyin_media_headers
from platforms.kuaishou import KS_UA
from platforms.sph import SPH_PREVIEW_HOST
from tasks import output_directory
from urls import _douyin_check_response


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
