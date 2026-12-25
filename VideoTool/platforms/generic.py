# -*- coding: utf-8 -*-
"""yt-dlp 通用通道：YouTube 校验、选项拼装、信息获取与通用下载。"""
from __future__ import annotations

import json
import os
import re
import subprocess
from urllib.parse import parse_qs, quote, unquote, urlparse

import requests

from core import (
    CREATE_NO_WINDOW, Cancelled, FFMPEG_DIR, NODE, QUALITY_FORMATS, SelectionChanged,
    YTDLP, _clean_stat, _decode, _extract_error, cookie_args, make_caption,
    platform_label, tool_env
)
from urls import is_bilibili_host, parse_bili_ref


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
