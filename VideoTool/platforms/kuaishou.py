# -*- coding: utf-8 -*-
"""快手：作品页解析、图集/视频识别与下载。"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

import requests

from core import (
    Cancelled, FFMPEG, _https_url, _verify_media_type, sanitize_filename, unique_path
)
from downloader import (
    _clean_task_file, _extract_audio, _run_images_task, _stream_to_file
)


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
