# -*- coding: utf-8 -*-
"""下载原语：流式写盘、音频抽取、图集任务与任务文件清理。"""
from __future__ import annotations

import subprocess
import time
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

import requests

from core import (
    CREATE_NO_WINDOW, Cancelled, FFMPEG, HEADERS_BILI, PartialDownload,
    SelectionChanged, UA, _extract_error, fmt_eta, fmt_speed, sanitize_filename,
    tool_env, unique_path
)
from urls import _douyin_check_response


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
