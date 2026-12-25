# -*- coding: utf-8 -*-
"""微信视频号：短链识别、Cookie 存取、官方/第三方/公开三条解析通道与下载。"""
from __future__ import annotations

import base64
import random
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

import requests

from core import (
    CREATE_NO_WINDOW, Cancelled, DATA_DIR, FFMPEG, NODE, SPH_COOKIE_PATH, SPH_SIGN_JS,
    SphLoginExpired, SphLoginRequired, SphRateLimited, UA, _decode, _extract_error,
    _https_url, _verify_media_type, logger, make_caption, sanitize_filename, tool_env,
    unique_path
)
from downloader import (
    _clean_task_file, _extract_audio, _run_images_task, _stream_to_file
)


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
