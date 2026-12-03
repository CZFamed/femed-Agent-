"""缩略图生成与磁盘缓存（复用项目自带 ffmpeg，不新增依赖）。

素材清单和召回结果里的每张卡片原先都直接加载原图（常见 2~3 MB 的 JPEG），
滚动一圈就要下载几十兆，浏览器解码也慢。这里用 ``imageio-ffmpeg`` 自带的
ffmpeg 生成 480 / 1600 像素宽的 JPEG，并按「文件大小 + 修改时间」缓存：

- 缓存位置：``<素材根目录的上一级>/Pulse缓存/缩略图``（与「Pulse导出」「Pulse回收站」同级，
  不放进素材目录，避免被当成素材扫进清单）。
- 源文件被替换 / 重新上传后，mtime 变了，旧缩略图自然失效，不会出现"图对不上"。
- 没有 ffmpeg、或格式不支持（PSD / 视频）时返回 ``None``，调用方退回原图逻辑。

不裁剪、不调色、不加字，只做整体降采样（与 AGENTS.md §3.6 的零修饰口径一致）。
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import threading
from pathlib import Path

from pulse.services.media.video import ffmpeg_executable

#: 能直接交给 ffmpeg 解码的位图格式（PSD 走 pulse.services.media.psd 的专用解码）
IMAGE_SUFFIXES: frozenset[str] = frozenset(
    {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tif", ".tiff"}
)

#: 缓存目录名（在素材根目录的上一级）
CACHE_DIR_NAME = "Pulse缓存"
CACHE_SUBDIR = "缩略图"

#: 列表卡片用的宽度
DEFAULT_WIDTH = 480
#: 预览大图用的宽度
PREVIEW_WIDTH = 1600
#: 允许的宽度（防止有人拿接口当图片处理服务刷）
ALLOWED_WIDTHS: tuple[int, ...] = (320, 480, 960, 1600)

#: ffmpeg 同时只跑一个：缩略图是秒级操作，串行比开一堆进程更稳
_LOCK = threading.Lock()


def cache_root_for(media_root: Path | str) -> Path:
    """缩略图缓存目录。"""
    return Path(media_root).resolve().parent / CACHE_DIR_NAME / CACHE_SUBDIR


def thumb_cache_path(source: Path, width: int, *, cache_root: Path) -> Path:
    """缓存文件名：源文件路径摘要 + 大小 + 修改时间 + 宽度（源文件一变就换新文件）。"""
    stat = source.stat()
    digest = hashlib.sha1(str(source.resolve()).encode("utf-8")).hexdigest()[:12]
    return Path(cache_root) / f"{digest}_{stat.st_size}_{int(stat.st_mtime)}_{width}.jpg"


def render_thumb(source: Path, width: int = DEFAULT_WIDTH, *, cache_root: Path) -> bytes | None:
    """生成（或读缓存）缩略图，返回 JPEG 字节；处理不了时返回 ``None``。"""
    if source.suffix.lower() not in IMAGE_SUFFIXES:
        return None
    if width not in ALLOWED_WIDTHS:
        width = DEFAULT_WIDTH
    try:
        target = thumb_cache_path(source, width, cache_root=cache_root)
    except OSError:
        return None
    if target.exists():
        try:
            return target.read_bytes()
        except OSError:
            return None
    exe = ffmpeg_executable()
    if not exe:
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
            "-vf",
            f"scale='min({width},iw)':-2",
            "-frames:v",
            "1",
            "-q:v",
            "4",
            str(tmp),
        ]
        try:
            subprocess.run(cmd, capture_output=True, timeout=30, check=False)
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
