"""浏览器可播放的视频：HEVC/H.265 转码成 H.264 并缓存。

**为什么要转**：手机拍的视频常是 HEVC（H.265，``hvc1``）。Windows 上的 Edge/Chrome
默认不带 HEVC 解码器（要装系统扩展），页面里 ``<video>`` 只会显示一块灰底、能拖进度但
没有画面——2026-11-25 用户截图就是这个现象。ffmpeg 能解 HEVC，转成 H.264 后浏览器直接播。

- 只有"浏览器放不了"的编码才转；H.264/VP8/VP9/AV1 原样返回，不做二次编码。
- 转码结果按「源文件大小 + 修改时间」缓存到 ``<素材根目录上级>/Pulse缓存/转码``，
  同一个视频只转一次。
- 长宽上限 1280px（预览够用），不裁剪、不调色、不加字。
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import threading
from pathlib import Path

from pulse.services.media.video import ffmpeg_executable

#: 浏览器（Edge/Chrome/Firefox 的常见构建）能直接解的编码
BROWSER_VIDEO_CODECS: frozenset[str] = frozenset({"h264", "vp8", "vp9", "av1"})

CACHE_SUBDIR = "转码"
MAX_WIDTH = 1280
TRANSCODE_TIMEOUT_S = 180

_CODEC_RE = re.compile(r"Video:\s*([a-zA-Z0-9_]+)")

_LOCK = threading.Lock()


def cache_root_for(media_root: Path | str) -> Path:
    """转码缓存目录（与「Pulse缓存/缩略图」同级）。"""
    return Path(media_root).resolve().parent / "Pulse缓存" / CACHE_SUBDIR


def codec_of(source: Path) -> str | None:
    """读视频的编码名（``h264`` / ``hevc`` …）；读不出来返回 ``None``。"""
    exe = ffmpeg_executable()
    if not exe:
        return None
    try:
        out = subprocess.run(
            [exe, "-hide_banner", "-i", str(source)],
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    text = out.stderr.decode("utf-8", "replace")
    match = _CODEC_RE.search(text)
    return match.group(1).strip().lower() if match else None


def is_browser_playable(source: Path) -> bool:
    codec = codec_of(source)
    return bool(codec) and codec in BROWSER_VIDEO_CODECS


def playable_cache_path(source: Path, *, cache_root: Path) -> Path:
    stat = source.stat()
    digest = hashlib.sha1(str(source.resolve()).encode("utf-8")).hexdigest()[:12]
    return Path(cache_root) / f"{digest}_{stat.st_size}_{int(stat.st_mtime)}.mp4"


def ensure_playable(source: Path, *, cache_root: Path) -> Path | None:
    """返回浏览器能播放的文件：本来就是 H.264 就返回原文件，否则转码（带缓存）。

    转不了（缺 ffmpeg / 文件损坏 / 超时）返回 ``None``。
    """
    codec = codec_of(source)
    if codec is None:
        return None
    if codec in BROWSER_VIDEO_CODECS:
        return source
    try:
        target = playable_cache_path(source, cache_root=cache_root)
    except OSError:
        return None
    if target.exists() and target.stat().st_size > 0:
        return target
    exe = ffmpeg_executable()
    if not exe:
        return None
    with _LOCK:
        if target.exists() and target.stat().st_size > 0:
            return target
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            return None
        tmp = target.with_name(f"{target.stem}.{os.getpid()}.tmp.mp4")
        cmd = [
            exe,
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(source),
            "-vf",
            f"scale='min({MAX_WIDTH},iw)':-2",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            "-f",
            "mp4",
            str(tmp),
        ]
        try:
            subprocess.run(
                cmd, capture_output=True, timeout=TRANSCODE_TIMEOUT_S, check=False
            )
            if not tmp.exists() or tmp.stat().st_size == 0:
                return None
            tmp.replace(target)
            return target
        except (OSError, subprocess.SubprocessError):
            return None
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def poster_frame(source: Path, *, cache_root: Path, width: int = 640) -> bytes | None:
    """视频首帧 JPEG（HEVC 也能抽）；抽不出来返回 ``None``。"""
    exe = ffmpeg_executable()
    if not exe:
        return None
    try:
        stat = source.stat()
    except OSError:
        return None
    digest = hashlib.sha1(str(source.resolve()).encode("utf-8")).hexdigest()[:12]
    target = Path(cache_root) / f"{digest}_{stat.st_size}_{int(stat.st_mtime)}_{width}.jpg"
    if target.exists():
        try:
            return target.read_bytes()
        except OSError:
            return None
    with _LOCK:
        if target.exists():
            try:
                return target.read_bytes()
            except OSError:
                return None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            return None
        tmp = target.with_name(f"{target.stem}.{os.getpid()}.tmp.jpg")
        cmd = [
            exe,
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(source),
            "-frames:v",
            "1",
            "-vf",
            f"scale='min({width},iw)':-2",
            "-q:v",
            "4",
            str(tmp),
        ]
        try:
            subprocess.run(cmd, capture_output=True, timeout=60, check=False)
            if not tmp.exists() or tmp.stat().st_size == 0:
                return None
            tmp.replace(target)
            return target.read_bytes()
        except (OSError, subprocess.SubprocessError):
            return None
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
