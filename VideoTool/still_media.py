"""Local, bounded detection of a still picture accompanied by audio."""
import json
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import requests


MAX_BYTES = 16 * 1024 * 1024
MAX_SECONDS = 300
MAX_FRAMES = 18000
_slots = threading.BoundedSemaphore(2)


class PreviewUnavailable(Exception):
    """The preview could not be checked. The regular video is still usable."""


def _run(command, seconds):
    return subprocess.run(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=seconds, check=True,
    )


def _input(path):
    return ["-protocol_whitelist", "file,pipe", "-f", "mov", "-threads", "2", "-i", str(path)]


def _frame_errors(result, frames):
    lines = result.stdout.splitlines()
    if len(lines) != frames:
        return None
    errors = []
    for line in lines:
        channels = re.findall(rb"mse_[yuv]:([\d.]+)", line)
        if len(channels) != 3:
            return None
        errors.append(max(map(float, channels)))
    return errors


def _still_with_card(errors, duration, source_duration, command):
    """Check the Douyin variant with a three-second end card and a moving corner mark."""
    if not source_duration or abs(duration - source_duration - 3) > 0.06:
        return False
    rate = len(errors) / duration
    end = round(rate * source_duration)
    # A distinct cut at the published end is required. Never assume the last
    # three seconds are a card based on length alone.
    if not 2 <= end < len(errors) or min(errors[end:]) < 64:
        return False
    body = errors[:end]
    if max(body) <= 4:
        return True
    switch = next(i for i, error in enumerate(body) if error > 4)
    if abs(switch / rate - 5) > 0.1 or max(body) > 16 or min(body[switch:]) <= 4:
        return False

    # Only the comparison copy ignores the two corners. The saved files always
    # use the complete, unmodified frame, including any platform watermark.
    verify = command.copy()
    vf = verify.index("-vf") + 1
    corners = ("drawbox=x=0:y=0:w=32:h=14:t=fill:c=black,"
               "drawbox=x=96:y=74:w=32:h=22:t=fill:c=black,")
    verify[vf] = verify[vf].replace("split[ref]", corners + "split[ref]")
    checked = _frame_errors(_run(verify, 15), len(errors))
    return bool(checked and max(checked[:end]) <= 4)


def inspect_clip(path, ffmpeg, source_duration=None):
    """Accept only a complete video with audible sound and no appreciable scene motion."""
    if not ffmpeg or path.stat().st_size > MAX_BYTES:
        return None
    probe = Path(ffmpeg).with_name("ffprobe.exe")
    result = _run([
        str(probe), "-v", "error", "-show_entries",
        "stream=codec_type,width,height,duration,nb_frames:stream_disposition=attached_pic"
        ":stream_side_data=rotation",
        "-of", "json", *_input(path),
    ], 8)
    streams = json.loads(result.stdout)["streams"]
    video = next((s for s in streams if s["codec_type"] == "video"), None)
    audio = next((s for s in streams if s["codec_type"] == "audio"), None)
    if not video or not audio or video.get("disposition", {}).get("attached_pic"):
        return None
    width, height = int(video["width"]), int(video["height"])
    frames, duration = int(video["nb_frames"]), float(video["duration"])
    if not (2 <= frames <= MAX_FRAMES and 0 < duration <= MAX_SECONDS
            and 0 < width * height <= 4096 * 2160 and 0 < float(audio["duration"]) <= MAX_SECONDS + 1):
        return None

    # Repeat the first frame as the reference. Comparing every frame catches even a
    # brief slide change and gradual motion, while tolerating small encoding errors.
    compare = ("scale=128:96:flags=area,format=yuv444p,split[ref][frames];"
               "[ref]trim=end_frame=1[still];[frames][still]psnr=stats_file=-")
    command = [
        str(ffmpeg), "-nostdin", "-hide_banner", "-nostats", "-xerror", "-noautorotate",
        *_input(path), "-map", "0:v:0", "-map", "0:a:0", "-filter_threads", "2",
        "-vf", compare, "-af", "volumedetect", "-frames:v", str(frames + 1), "-f", "null", "-",
    ]
    if source_duration and abs(duration - source_duration - 3) <= 0.06:
        command[command.index("-af") + 1] = "atrim=duration=%.6f,volumedetect" % source_duration
    decoded = _run(command, 15)
    volume = re.search(rb"max_volume:\s*(-?[\d.]+) dB", decoded.stderr)
    if not volume or float(volume[1]) < -65:
        return None
    errors = _frame_errors(decoded, frames)
    if not errors:
        return None
    # Per-channel RMS <= 2/255, including chroma (same-luminance slide changes).
    if max(errors) > 4:
        if not _still_with_card(errors, duration, source_duration, command):
            return None
        duration = source_duration
    # PNG export honors the display matrix (portrait phone clips).
    if any(int(side.get("rotation", 0)) % 180 == 90 for side in video.get("side_data_list", [])):
        width, height = height, width
    return {"width": width, "height": height, "seconds": duration}


def detect(urls, headers, duration, ffmpeg, *, check_response=None):
    """A failed preview must never prevent a normal video download."""
    if duration > MAX_SECONDS:
        return None
    if not ffmpeg or not _slots.acquire(blocking=False):
        raise PreviewUnavailable()
    try:
        deadline = time.monotonic() + 12
        with tempfile.TemporaryDirectory(prefix="video-preview-") as folder:
            path = Path(folder) / "check.mp4"
            # Retry a transient transfer failure once, even with only one source.
            for url in (urls[:2] if len(urls) > 1 else urls * 2):
                if time.monotonic() >= deadline:
                    break
                try:
                    with requests.get(url, stream=True, headers=headers, timeout=(3, 4)) as r:
                        if check_response:
                            check_response(r)
                        if r.status_code != 200:
                            continue
                        size = int(r.headers.get("Content-Length") or 0)
                        if size > MAX_BYTES:
                            return None
                        with path.open("wb") as out:
                            for block in r.iter_content(65536):
                                if out.tell() + len(block) > MAX_BYTES:
                                    return None
                                if time.monotonic() >= deadline:
                                    raise PreviewUnavailable()
                                out.write(block)
                            if out.tell() < 32 or (size and size != out.tell()):
                                continue
                    with path.open("rb") as src:
                        if src.read(8)[4:] != b"ftyp":
                            continue
                    return inspect_clip(path, ffmpeg, duration)
                except requests.RequestException:
                    continue
            raise PreviewUnavailable()
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, IndexError) as exc:
        raise PreviewUnavailable() from exc
    finally:
        _slots.release()


def write_png(path, output, ffmpeg, source_duration=None):
    """Verify the freshly resolved file before exporting a full-size frame."""
    try:
        info = inspect_clip(path, ffmpeg, source_duration)
        if not info:
            raise RuntimeError("未能确认这段视频为单图配乐，请重新解析或选择下载视频。")
        _run([
            str(ffmpeg), "-nostdin", "-v", "error", "-xerror", "-y",
            "-ss", str(min(2, info["seconds"] / 2)), *_input(path),
            "-map", "0:v:0", "-frames:v", "1", "-c:v", "png", "-threads", "2", str(output),
        ], 12)
        with output.open("rb") as src:
            if src.read(8) != b"\x89PNG\r\n\x1a\n":
                raise RuntimeError("图片导出不完整，请重试。")
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, IndexError):
        raise RuntimeError("视频截帧失败，请重新解析并检查 FFmpeg 和 FFprobe。") from None
