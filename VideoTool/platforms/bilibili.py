# -*- coding: utf-8 -*-
"""哔哩哔哩：稿件信息、播放地址与分 P 下载。"""
from __future__ import annotations

from pathlib import Path

import requests

from core import (
    Cancelled, FFMPEG, HEADERS_BILI, QN_LABEL, SelectionChanged, make_caption,
    sanitize_filename, unique_path
)
from downloader import _clean_task_file, _extract_audio, _stream_to_file
from urls import parse_bili_ref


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
