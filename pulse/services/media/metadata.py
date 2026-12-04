"""素材元数据剥离（所有者：root）。

为什么要做：手机拍的图片 / 视频里内嵌 GPS 坐标、设备型号、机身序列号、编辑软件与
拍摄时间。素材库导出是字节级复制，这些信息会原样随素材包发给客户、发到平台——
"这张照片在哪拍的、用什么设备拍的"本来不该外流（报告 §8.2 的涉密与溯源风险）。

边界（重要）：

- **只删元数据段，不动像素**，所以不违反"产品图只能实拍、不做修饰"（AGENTS.md §3.6）；
- 照片方向标记（EXIF Orientation）必须保留，否则竖拍照片在浏览器/平台上会横过来，
  等于把"删元数据"做成了"改画面"；
- 拍摄时间不属于敏感信息，删掉可惜：解析出来交给入库流程写进描述文件；
- 解析失败**绝不阻断入库**：原样返回并在报告里说明原因。宁可留下一张带元数据的
  正常照片，也不能因为某个段结构不合预期就把素材挡在库外。
"""

from __future__ import annotations

import struct
import subprocess
import tempfile
import zlib
from dataclasses import dataclass
from pathlib import Path

from pulse.services.media.config import ALLOWED_VIDEO_SUFFIXES

PSD_SUFFIXES: frozenset[str] = frozenset({".psd", ".psb"})

#: JPEG 里承载 EXIF / XMP 的 APP1 段标识
_JPEG_EXIF_HEADERS: tuple[bytes, ...] = (b"Exif\x00\x00", b"exif\x00\x00")
#: 普通 XMP 用 xap/ 命名空间，扩展 XMP（大块元数据）用 xmp/extension/——
#: 后者同样可能带 GPS/设备信息，只删前者会把"扩展 XMP"留在图里。
_JPEG_XMP_PREFIXES: tuple[bytes, ...] = (
    b"http://ns.adobe.com/xap/",
    b"http://ns.adobe.com/xmp/",
)
_JPEG_IPTC_PREFIX = b"Photoshop 3.0\x00"

#: 单个 TIFF 字段类型占用的字节数
_TIFF_TYPE_SIZES: dict[int, int] = {
    1: 1,  # BYTE
    2: 1,  # ASCII
    3: 2,  # SHORT
    4: 4,  # LONG
    5: 8,  # RATIONAL
    6: 1,  # SBYTE
    7: 1,  # UNDEFINED
    8: 2,  # SSHORT
    9: 4,  # SLONG
    10: 8,  # SRATIONAL
    11: 4,  # FLOAT
    12: 8,  # DOUBLE
}


@dataclass(frozen=True)
class MetadataReport:
    """一次剥离的结果（同时写进描述文件，便于事后审计）。"""

    #: 是否完成处理（格式里本来就没有元数据也算完成）
    stripped: bool = False
    #: 删掉的元数据类型，如 ("EXIF", "XMP")
    removed: tuple[str, ...] = ()
    #: 拍摄时间（EXIF DateTimeOriginal，原样保留为字符串）
    captured_at: str = ""
    #: 是否带 GPS 信息
    gps: bool = False
    #: 设备型号（Make + Model）
    device: str = ""
    #: 机身 / 镜头序列号
    serial: str = ""
    #: 未剥离或部分失败时的说明
    note: str = ""

    def as_payload(self) -> dict[str, object]:
        return {
            "stripped": self.stripped,
            "removed": list(self.removed),
            "captured_at": self.captured_at,
            "gps": self.gps,
            "device": self.device,
            "serial": self.serial,
            "note": self.note,
        }


def strip_metadata(file_name: str, payload: bytes) -> tuple[bytes, MetadataReport]:
    """剥离一份素材的元数据，返回 ``(新内容, 报告)``。

    任何解析异常都退回原始内容并写进报告——入库流程不因元数据而失败。
    """
    suffix = Path(file_name).suffix.lower()
    try:
        if suffix in (".jpg", ".jpeg"):
            return _strip_jpeg(payload)
        if suffix == ".png":
            return _strip_png(payload)
        if suffix == ".webp":
            return _strip_webp(payload)
        if suffix in PSD_SUFFIXES:
            return _strip_psd(payload)
        if suffix == ".bmp":
            # BMP 没有 EXIF/GPS 段（最多带 ICC 色彩配置，不属于个人信息）
            return payload, MetadataReport(stripped=True, note="BMP 不含 EXIF/GPS 段")
        if suffix in ALLOWED_VIDEO_SUFFIXES:
            return _strip_video(payload, suffix)
    except Exception as exc:  # noqa: BLE001 - 任何结构异常都不该挡住入库
        return payload, MetadataReport(
            note=f"{suffix or '该格式'} 元数据未剥离（解析失败：{exc}）"
        )
    return payload, MetadataReport(note=f"{suffix or '该格式'} 不做元数据剥离")


# ---------- JPEG ----------


def _strip_jpeg(payload: bytes) -> tuple[bytes, MetadataReport]:
    if not payload.startswith(b"\xff\xd8"):
        raise ValueError("缺少 SOI 标记，不是 JPEG")
    out = bytearray(b"\xff\xd8")
    index = 2
    removed: list[str] = []
    info: dict[str, object] = {}
    insert_at: int | None = None
    note = ""

    while index + 1 < len(payload):
        if payload[index] != 0xFF:
            raise ValueError("段标记异常")
        marker = payload[index + 1]
        if marker == 0xFF:  # 填充字节
            index += 1
            continue
        if marker == 0x00:
            raise ValueError("段标记异常")
        if marker == 0xD9:  # EOI
            out += payload[index : index + 2]
            index += 2
            break
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:
            out += payload[index : index + 2]
            index += 2
            continue
        if index + 4 > len(payload):
            raise ValueError("段头被截断")
        (length,) = struct.unpack(">H", payload[index + 2 : index + 4])
        if length < 2:
            raise ValueError("段长度非法")
        end = index + 2 + length
        if end > len(payload):
            raise ValueError("段长度越界")
        segment = payload[index:end]
        body = segment[4:]

        if marker == 0xE1 and body[:6] in _JPEG_EXIF_HEADERS:
            removed.append("EXIF")
            try:
                # 合并而不是覆盖：XMP 段（可能先出现）里解析出的 gps 标记要保留
                info = {**info, **(_read_tiff(body[6:]) or {})}
            except (IndexError, struct.error, ValueError) as exc:
                note = f"EXIF 结构无法解析，已整体删除（方向信息未保留）：{exc}"
            if insert_at is None:
                insert_at = len(out)
        elif marker == 0xE1 and any(
            body.startswith(prefix) for prefix in _JPEG_XMP_PREFIXES
        ):
            removed.append("XMP")
            # 扩展 XMP 常带 GPS / 设备信息；整段删除后按"可能含 GPS"保守登记
            if b"GPS" in body:
                info["gps"] = True
        elif marker == 0xED and body.startswith(_JPEG_IPTC_PREFIX):
            removed.append("IPTC/Photoshop")
        elif marker == 0xFE:  # COM 注释里经常带设备/作者信息
            removed.append("注释")
        else:
            out += segment

        index = end
        if marker == 0xDA:  # SOS：后面是压缩数据，原样照抄到文件尾
            out += payload[end:]
            index = len(payload)
            break

    orientation = int(info.get("orientation") or 1)  # type: ignore[arg-type]
    if 2 <= orientation <= 8:
        # 只留一个方向标签，其余 EXIF 一概不带，既不会转错方向也不泄露信息
        position = insert_at if insert_at is not None else 2
        out[position:position] = _minimal_exif_app1(orientation)

    return bytes(out), MetadataReport(
        stripped=True,
        removed=tuple(dict.fromkeys(removed)),
        captured_at=str(info.get("captured_at") or ""),
        gps=bool(info.get("gps")),
        device=str(info.get("device") or ""),
        serial=str(info.get("serial") or ""),
        note=note,
    )


def _read_tiff(tiff: bytes) -> dict[str, object]:
    """从 TIFF 结构里读出需要的几个标签（其余一律不要）。"""
    if tiff[:4] == b"II*\x00":
        endian = "<"
    elif tiff[:4] == b"MM\x00*":
        endian = ">"
    else:
        raise ValueError("不是 TIFF 头")

    def read_ifd(offset: int) -> dict[int, tuple[int, int, bytes]]:
        if offset + 2 > len(tiff):
            raise ValueError("IFD 越界")
        (count,) = struct.unpack(endian + "H", tiff[offset : offset + 2])
        if offset + 2 + count * 12 > len(tiff):
            raise ValueError("IFD 越界")
        entries: dict[int, tuple[int, int, bytes]] = {}
        for item in range(count):
            base = offset + 2 + item * 12
            tag, typ, num = struct.unpack(endian + "HHI", tiff[base : base + 8])
            entries[tag] = (typ, num, tiff[base + 8 : base + 12])
        return entries

    def raw(entry: tuple[int, int, bytes]) -> bytes:
        typ, num, field = entry
        size = _TIFF_TYPE_SIZES.get(typ, 1) * num
        if size <= 4:
            return field[:size]
        (offset,) = struct.unpack(endian + "I", field)
        if offset + size > len(tiff):
            raise ValueError("字段值越界")
        return tiff[offset : offset + size]

    def text(entry: tuple[int, int, bytes]) -> str:
        return raw(entry).split(b"\x00")[0].decode("utf-8", "replace").strip()

    def short(entry: tuple[int, int, bytes]) -> int | None:
        data = raw(entry)
        if len(data) < 2:
            return None
        return struct.unpack(endian + "H", data[:2])[0]

    (first,) = struct.unpack(endian + "I", tiff[4:8])
    root = read_ifd(first)
    result: dict[str, object] = {}

    if 0x0112 in root:
        orientation = short(root[0x0112])
        if orientation:
            result["orientation"] = orientation
    device_parts = [
        text(root[tag]) for tag in (0x010F, 0x0110) if tag in root and text(root[tag])
    ]
    if device_parts:
        result["device"] = " ".join(device_parts)
    if 0x0132 in root:
        result["captured_at"] = text(root[0x0132])

    exif: dict[int, tuple[int, int, bytes]] = {}
    if 0x8769 in root:
        (exif_offset,) = struct.unpack(endian + "I", raw(root[0x8769])[:4])
        exif = read_ifd(exif_offset)
        for tag in (0x9003, 0x9004):
            if tag in exif and text(exif[tag]):
                result["captured_at"] = text(exif[tag])
                break
        serials = [text(exif[tag]) for tag in (0xA431, 0xA435) if tag in exif]
        serials = [item for item in serials if item]
        if serials:
            result["serial"] = " / ".join(serials)

    if 0x8825 in root:
        (gps_offset,) = struct.unpack(endian + "I", raw(root[0x8825])[:4])
        if gps_offset:
            result["gps"] = True
    return result


def _minimal_tiff(orientation: int) -> bytes:
    """只含方向标签的最小 TIFF 结构（小端 TIFF，IFD0 一条记录）。

    JPEG 的 EXIF APP1、PNG 的 eXIf 块、WebP 的 EXIF 块承载的都是这段 TIFF，
    只是外层包装不同，所以抽出来共用。
    """
    tiff = bytearray()
    tiff += b"II*\x00" + struct.pack("<I", 8)  # TIFF 头，IFD0 从第 8 字节开始
    tiff += struct.pack("<H", 1)  # 一条记录
    tiff += struct.pack("<HHI", 0x0112, 3, 1) + struct.pack("<HH", orientation, 0)
    tiff += struct.pack("<I", 0)  # 没有下一个 IFD
    return bytes(tiff)


def _minimal_exif_app1(orientation: int) -> bytes:
    """只含方向标签的最小 EXIF 段（JPEG APP1 包装）。"""
    body = b"Exif\x00\x00" + _minimal_tiff(orientation)
    return b"\xff\xe1" + struct.pack(">H", len(body) + 2) + body


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    """按 PNG 规范拼一个块：长度 + 类型 + 数据 + CRC32（类型与数据）。"""
    return (
        struct.pack(">I", len(data))
        + chunk_type
        + data
        + struct.pack(">I", zlib.crc32(chunk_type + data) & 0xFFFFFFFF)
    )


# ---------- PNG ----------


def _strip_png(payload: bytes) -> tuple[bytes, MetadataReport]:
    if not payload.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("PNG 签名不匹配")
    names = {
        b"eXIf": "EXIF",
        b"tEXt": "PNG 文本",
        b"zTXt": "PNG 文本",
        b"iTXt": "PNG 文本",
        b"tIME": "修改时间",
    }
    out = bytearray(payload[:8])
    removed: list[str] = []
    orientation: int | None = None
    insert_at: int | None = None
    pos = 8
    while pos + 8 <= len(payload):
        (length,) = struct.unpack(">I", payload[pos : pos + 4])
        ctype = payload[pos + 4 : pos + 8]
        end = pos + 12 + length
        if end > len(payload):
            raise ValueError("PNG 块长度越界")
        if ctype in names:
            removed.append(names[ctype])
            if ctype == b"eXIf":
                try:
                    parsed = _read_tiff(payload[pos + 8 : pos + 8 + length])
                    orientation = int(parsed.get("orientation") or 1)  # type: ignore[arg-type]
                except (IndexError, struct.error, ValueError):
                    orientation = None
        else:
            out += payload[pos:end]
            if ctype == b"IHDR":
                insert_at = len(out)
        pos = end
        if ctype == b"IEND":
            break
    if pos < len(payload):
        out += payload[pos:]
    kept_orientation = orientation is not None and 2 <= orientation <= 8
    if kept_orientation:
        # 只留方向标签：否则竖拍 PNG 删掉 eXIf 后，浏览器/平台会把图横过来
        position = insert_at if insert_at is not None else 8
        out[position:position] = _png_chunk(b"eXIf", _minimal_tiff(int(orientation)))
    return bytes(out), MetadataReport(
        stripped=True,
        removed=tuple(dict.fromkeys(removed)),
        note="eXIf 已删除，方向标记已保留" if kept_orientation else "",
    )


# ---------- WebP ----------


def _strip_webp(payload: bytes) -> tuple[bytes, MetadataReport]:
    if payload[:4] != b"RIFF" or payload[8:12] != b"WEBP":
        raise ValueError("不是 WebP")
    chunks: list[tuple[bytes, bytes]] = []
    removed: list[str] = []
    orientation: int | None = None
    pos = 12
    while pos + 8 <= len(payload):
        fourcc = payload[pos : pos + 4]
        (size,) = struct.unpack("<I", payload[pos + 4 : pos + 8])
        data_end = pos + 8 + size
        if data_end > len(payload):
            raise ValueError("WebP 块长度越界")
        data = payload[pos + 8 : data_end]
        pos = data_end + (size & 1)
        if fourcc in (b"EXIF", b"XMP "):
            removed.append("EXIF" if fourcc == b"EXIF" else "XMP")
            if fourcc == b"EXIF":
                tiff = data[6:] if data.startswith(b"Exif\x00\x00") else data
                try:
                    parsed = _read_tiff(tiff)
                    orientation = int(parsed.get("orientation") or 1)  # type: ignore[arg-type]
                except (IndexError, struct.error, ValueError):
                    orientation = None
            continue
        if fourcc == b"VP8X" and data:
            # 清掉 VP8X 里的 EXIF / XMP 标志位，避免解码器去找已经删掉的块；
            # 方向标记要保留时，后面会把 EXIF 标志位重新置上。
            flags = bytearray(data)
            flags[0] &= ~0x0C
            data = bytes(flags)
        chunks.append((fourcc, data))

    kept_orientation = orientation is not None and 2 <= orientation <= 8
    if kept_orientation:
        # EXIF 块只保留方向标签，避免竖拍 WebP 被浏览器横过来
        index = next(
            (i for i, (fourcc, _) in enumerate(chunks) if fourcc == b"VP8X"), -1
        )
        chunks.insert(index + 1, (b"EXIF", _minimal_tiff(int(orientation))))
        for i, (fourcc, data) in enumerate(chunks):
            if fourcc == b"VP8X" and data:
                flags = bytearray(data)
                flags[0] |= 0x08  # VP8X 的 EXIF 标志位
                chunks[i] = (fourcc, bytes(flags))

    body = b"".join(
        fourcc + struct.pack("<I", len(data)) + data + (b"\x00" if len(data) & 1 else b"")
        for fourcc, data in chunks
    )
    out = b"RIFF" + struct.pack("<I", len(body) + 4) + b"WEBP" + body
    return out, MetadataReport(
        stripped=True,
        removed=tuple(dict.fromkeys(removed)),
        note="EXIF 已删除，方向标记已保留" if kept_orientation else "",
    )


# ---------- PSD / PSB ----------

#: 图像资源块 ID → 元数据类型（Photoshop 规范）
_PSD_RESOURCE_NAMES: dict[int, str] = {
    0x0404: "IPTC",
    0x0422: "EXIF",
    0x0423: "EXIF",
    0x0424: "XMP",
}


def _strip_psd(payload: bytes) -> tuple[bytes, MetadataReport]:
    if payload[:4] != b"8BPS":
        raise ValueError("不是 PSD/PSB")
    pos = 26
    if pos + 4 > len(payload):
        raise ValueError("PSD 头被截断")
    (color_mode_length,) = struct.unpack(">I", payload[pos : pos + 4])
    pos += 4 + color_mode_length
    if pos + 4 > len(payload):
        raise ValueError("PSD 颜色模式段被截断")
    (resources_length,) = struct.unpack(">I", payload[pos : pos + 4])
    resources_start = pos + 4
    resources_end = resources_start + resources_length
    if resources_end > len(payload):
        raise ValueError("PSD 图像资源段越界")

    kept: list[bytes] = []
    removed: list[str] = []
    cursor = resources_start
    while cursor + 12 <= resources_end:
        signature = payload[cursor : cursor + 4]
        if signature not in (b"8BIM", b"8B64"):
            raise ValueError("图像资源签名异常")
        (resource_id,) = struct.unpack(">H", payload[cursor + 4 : cursor + 6])
        name_length = payload[cursor + 6]
        name_field = 1 + name_length
        if name_field % 2:
            name_field += 1
        size_pos = cursor + 6 + name_field
        if size_pos + 4 > resources_end:
            raise ValueError("图像资源块被截断")
        (size,) = struct.unpack(">I", payload[size_pos : size_pos + 4])
        data_start = size_pos + 4
        data_end = data_start + size
        if data_end > resources_end:
            raise ValueError("图像资源块越界")
        block_end = data_end + (size & 1)
        if resource_id in _PSD_RESOURCE_NAMES:
            removed.append(_PSD_RESOURCE_NAMES[resource_id])
        else:
            kept.append(payload[cursor:block_end])
        cursor = block_end
    if cursor != resources_end:
        raise ValueError("图像资源段有残余字节")

    resources = b"".join(kept)
    out = (
        payload[:pos]
        + struct.pack(">I", len(resources))
        + resources
        + payload[resources_end:]
    )
    return out, MetadataReport(stripped=True, removed=tuple(dict.fromkeys(removed)))


# ---------- 视频 ----------


def _strip_video(payload: bytes, suffix: str) -> tuple[bytes, MetadataReport]:
    try:
        from imageio_ffmpeg import get_ffmpeg_exe

        ffmpeg = get_ffmpeg_exe()
    except Exception as exc:  # noqa: BLE001 - 缺 ffmpeg 时退回原文件，不阻断入库
        return payload, MetadataReport(note=f"视频元数据未剥离（找不到 ffmpeg：{exc}）")

    with tempfile.TemporaryDirectory(prefix="pulse-meta-") as tmp:
        source = Path(tmp) / f"in{suffix}"
        target = Path(tmp) / f"out{suffix}"
        source.write_bytes(payload)
        command = [
            ffmpeg,
            "-v",
            "error",
            "-y",
            "-i",
            str(source),
            # 不重新编码：容器层重封装，轨道数据原样搬过去，画面质量不受影响
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-c",
            "copy",
            str(target),
        ]
        try:
            completed = subprocess.run(
                command, capture_output=True, timeout=180, check=False
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return payload, MetadataReport(note=f"视频元数据未剥离（ffmpeg 执行失败：{exc}）")
        if completed.returncode != 0 or not target.is_file() or target.stat().st_size == 0:
            lines = completed.stderr.decode("utf-8", "replace").strip().splitlines()
            detail = lines[-1] if lines else "无输出"
            return payload, MetadataReport(
                note=f"视频元数据未剥离（ffmpeg 返回 {completed.returncode}：{detail}）"
            )
        return target.read_bytes(), MetadataReport(
            stripped=True,
            removed=("视频元数据（GPS/设备/时间）",),
            note="已用 ffmpeg -c copy 重封装，未重新编码",
        )
