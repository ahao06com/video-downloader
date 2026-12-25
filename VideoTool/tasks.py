# -*- coding: utf-8 -*-
"""任务层：Task 模型、解析入口 build_info、任务调度与创建/取消。"""
from __future__ import annotations

import os
import subprocess
import threading
import time
import uuid
from pathlib import Path

from core import (
    COOKIE_CHOICES, CREATE_NO_WINDOW, Cancelled, PartialDownload, QUALITY_CHOICES,
    SelectionChanged, TASKS, TASKS_LOCK, _clean_text, _verify_media_type, load_config,
    logger, save_config
)
from platforms.bilibili import bilibili_info, run_bilibili_task
from platforms.douyin import douyin_share_info, run_douyin_note_task, run_douyin_video_task
from platforms.generic import run_generic_task, ytdlp_info
from platforms.kuaishou import is_kuaishou_host, kuaishou_info, run_kuaishou_task
from platforms.sph import is_sph_url, run_sph_task, sph_info
from urls import (
    extract_url, is_bilibili_host, is_douyin_host, parse_bili_ref
)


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
