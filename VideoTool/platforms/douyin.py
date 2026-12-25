# -*- coding: utf-8 -*-
"""抖音：分享页解析（视频与图文）、播放地址提取与下载。"""
from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

import requests
import still_media

from core import (
    Cancelled, FFMPEG, UA, _https_url, logger, sanitize_filename, unique_path
)
from downloader import (
    _clean_task_file, _extract_audio, _run_images_task, _stream_to_file
)
from urls import (
    DOUYIN_NOTE_RE, DOUYIN_VIDEO_RE, _douyin_check_response, _douyin_marked,
    is_douyin_host
)


DOUYIN_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)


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
