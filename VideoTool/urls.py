# -*- coding: utf-8 -*-
"""链接识别：从分享文案提取 URL、平台判定、B 站/抖音链接归一化与抖音响应校验。"""
from __future__ import annotations

import re
from urllib.parse import parse_qs, quote, unquote, urlparse

import requests

from core import HEADERS_BILI


URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)


BV_RE = re.compile(r"(BV[0-9A-Za-z]{10})")


AV_RE = re.compile(r"/video/av(\d+)", re.I)


TRAIL_PUNCT = "，。；！？、）》】」』,.;!?)"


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
