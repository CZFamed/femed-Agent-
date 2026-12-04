"""元数据剥离测试：GPS / 设备 / 序列号必须删掉，方向与像素必须留下。"""

from __future__ import annotations

import struct
import zlib

from pulse.services.media.metadata import _minimal_tiff, _read_tiff, strip_metadata

# ---------- 合成带个人信息的素材 ----------


def _tiff_with_personal_data(*, orientation: int, with_gps: bool = True) -> bytes:
    """组一份带 Make/Model/序列号/DateTimeOriginal/GPS 指针的最小 TIFF。"""
    make = b"PulseCam\x00"
    model = b"PC-1\x00"
    stamp = b"2026:09:11 08:00:00\x00"
    stamp_original = b"2026:09:11 06:30:00\x00"
    serial = b"SN123456\x00"
    latitude_ref = b"N\x00"

    ifd0_at = 8
    exif_at = ifd0_at + 2 + 6 * 12 + 4
    gps_at = exif_at + 2 + 2 * 12 + 4
    data_at = gps_at + 2 + 12 + 4
    off_make = data_at
    off_model = off_make + len(make)
    off_stamp = off_model + len(model)
    off_stamp_original = off_stamp + len(stamp)
    off_serial = off_stamp_original + len(stamp_original)

    def u16(value: int) -> bytes:
        return struct.pack("<H", value)

    def u32(value: int) -> bytes:
        return struct.pack("<I", value)

    ifd0 = u16(6) + b"".join(
        [
            struct.pack("<HHI", 0x010F, 2, len(make)) + u32(off_make),
            struct.pack("<HHI", 0x0110, 2, len(model)) + u32(off_model),
            struct.pack("<HHI", 0x0112, 3, 1) + u16(orientation) + b"\x00\x00",
            struct.pack("<HHI", 0x0132, 2, len(stamp)) + u32(off_stamp),
            struct.pack("<HHI", 0x8769, 4, 1) + u32(exif_at),
            struct.pack("<HHI", 0x8825, 4, 1) + u32(gps_at if with_gps else 0),
        ]
    ) + u32(0)
    exif = u16(2) + b"".join(
        [
            struct.pack("<HHI", 0x9003, 2, len(stamp_original)) + u32(off_stamp_original),
            struct.pack("<HHI", 0xA431, 2, len(serial)) + u32(off_serial),
        ]
    ) + u32(0)
    gps = u16(1) + struct.pack("<HHI", 0x0001, 2, len(latitude_ref)) + latitude_ref.ljust(
        4, b"\x00"
    ) + u32(0)

    return (
        b"II*\x00"
        + u32(8)
        + ifd0
        + exif
        + gps
        + make
        + model
        + stamp
        + stamp_original
        + serial
    )


def _jpeg_with_exif(*, orientation: int = 6, with_gps: bool = True) -> bytes:
    tiff = _tiff_with_personal_data(orientation=orientation, with_gps=with_gps)
    exif_body = b"Exif\x00\x00" + tiff
    app0 = (
        b"\xff\xe0"
        + struct.pack(">H", 16)
        + b"JFIF\x00\x01\x02\x00\x00\x01\x00\x01\x00\x00"
    )
    app1 = b"\xff\xe1" + struct.pack(">H", len(exif_body) + 2) + exif_body
    comment = b"shot by PulseCam at customer site"
    com = b"\xff\xfe" + struct.pack(">H", len(comment) + 2) + comment
    sos = b"\xff\xda" + struct.pack(">H", 8) + b"\x01\x01\x00\x00\x3f\x00"
    scan = b"\x12\x34\x56\x78"
    return b"\xff\xd8" + app0 + app1 + com + sos + scan + b"\xff\xd9"


def _png_chunk(ctype: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)


def _png_with_text() -> bytes:
    ihdr = _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    text = _png_chunk(b"tEXt", b"Author\x00someone@example.com")
    exif = _png_chunk(b"eXIf", b"II*\x00garbage")
    modified = _png_chunk(b"tIME", b"\x07\xea\x0b\x1a\x08\x00\x00")
    idat = _png_chunk(b"IDAT", b"\x78\x9c\x03\x00\x00\x00\x00\x01")
    iend = _png_chunk(b"IEND", b"")
    return b"\x89PNG\r\n\x1a\n" + ihdr + text + exif + modified + idat + iend


def _webp_with_exif() -> bytes:
    vp8x = b"VP8X" + struct.pack("<I", 10) + bytes([0x08, 0x00, 0x00, 0x00]) + b"\x00" * 6
    exif = b"EXIF" + struct.pack("<I", 6) + b"II*\x00ab"
    body = vp8x + exif
    return b"RIFF" + struct.pack("<I", len(body) + 4) + b"WEBP" + body


def _psd_block(resource_id: int, data: bytes) -> bytes:
    block = (
        b"8BIM"
        + struct.pack(">H", resource_id)
        + b"\x00\x00"
        + struct.pack(">I", len(data))
        + data
    )
    if len(data) & 1:
        block += b"\x00"
    return block


def _psd_with_resources() -> bytes:
    header = (
        b"8BPS"
        + struct.pack(">H", 1)
        + b"\x00" * 6
        + struct.pack(">H", 3)
        + struct.pack(">I", 10)
        + struct.pack(">I", 10)
        + struct.pack(">H", 8)
        + struct.pack(">H", 3)
    )
    resources = (
        _psd_block(0x0402, b"caption-ish")  # 分辨率信息，留着
        + _psd_block(0x0404, b"IPTC payload")
        + _psd_block(0x0423, b"Exif payload")
        + _psd_block(0x0424, b"XMP payload")
    )
    return (
        header
        + struct.pack(">I", 0)
        + struct.pack(">I", len(resources))
        + resources
        + struct.pack(">I", 0)
        + b"\x00\x00"
    )


# ---------- JPEG ----------


def test_jpeg_drops_gps_device_and_serial_but_keeps_orientation() -> None:
    stripped, report = strip_metadata("IMG_0001.jpg", _jpeg_with_exif(orientation=6))

    assert report.stripped is True
    assert "EXIF" in report.removed
    assert "注释" in report.removed
    assert report.gps is True
    assert report.device == "PulseCam PC-1"
    assert report.serial == "SN123456"
    assert report.captured_at == "2026:09:11 06:30:00"

    assert b"PulseCam" not in stripped
    assert b"SN123456" not in stripped
    assert b"customer site" not in stripped
    assert b"2026:09:11 06:30:00" not in stripped

    # 像素数据与文件骨架原样保留
    assert stripped.startswith(b"\xff\xd8")
    assert stripped.endswith(b"\xff\xd9")
    assert b"\x12\x34\x56\x78" in stripped

    # 只留一个方向标签的 EXIF 段，且方向还是 6
    assert b"\xff\xe1" in stripped
    assert _read_tiff(_jpeg_app1_tiff(stripped))["orientation"] == 6


def test_jpeg_with_upright_orientation_keeps_no_exif_at_all() -> None:
    stripped, report = strip_metadata("IMG_0002.jpg", _jpeg_with_exif(orientation=1))

    assert report.stripped is True
    assert b"\xff\xe1" not in stripped
    assert b"Exif" not in stripped


def test_jpeg_without_gps_reports_no_gps() -> None:
    _, report = strip_metadata("IMG_0003.jpg", _jpeg_with_exif(with_gps=False))

    assert report.gps is False
    assert report.captured_at == "2026:09:11 06:30:00"


def test_broken_jpeg_is_returned_untouched_and_explained() -> None:
    payload = b"\xff\xd8\xff\xe0" + b"pulse-test-image" * 4

    stripped, report = strip_metadata("fake.jpg", payload)

    assert stripped == payload
    assert report.stripped is False
    assert "解析失败" in report.note


def _jpeg_app1_tiff(payload: bytes) -> bytes:
    """取出剥离后保留的最小 APP1 段里的 TIFF 结构。"""
    marker = payload.index(b"\xff\xe1")
    (length,) = struct.unpack(">H", payload[marker + 2 : marker + 4])
    body = payload[marker + 4 : marker + 2 + length]
    return body[6:]


# ---------- PNG ----------


def test_png_drops_text_exif_and_time_chunks() -> None:
    stripped, report = strip_metadata("board.png", _png_with_text())

    assert report.stripped is True
    assert "PNG 文本" in report.removed
    assert "EXIF" in report.removed
    assert "修改时间" in report.removed

    assert b"tEXt" not in stripped
    assert b"eXIf" not in stripped
    assert b"tIME" not in stripped
    assert b"someone@example.com" not in stripped
    # 图像块仍在，文件还是合法 PNG
    assert stripped.startswith(b"\x89PNG\r\n\x1a\n")
    assert b"IHDR" in stripped and b"IDAT" in stripped and stripped.endswith(b"IEND\xaeB`\x82")


# ---------- WebP ----------


def test_webp_drops_exif_chunk_and_clears_flag() -> None:
    stripped, report = strip_metadata("part.webp", _webp_with_exif())

    assert report.stripped is True
    assert "EXIF" in report.removed
    assert b"EXIF" not in stripped

    # RIFF 长度与实际内容一致，VP8X 的 EXIF 标志位被清掉
    (riff_size,) = struct.unpack("<I", stripped[4:8])
    assert riff_size == len(stripped) - 8
    vp8x_at = stripped.index(b"VP8X") + 8
    assert stripped[vp8x_at] & 0x0C == 0


# ---------- PSD ----------


def test_psd_drops_iptc_exif_and_xmp_resources() -> None:
    stripped, report = strip_metadata("retouch.psd", _psd_with_resources())

    assert report.stripped is True
    assert "IPTC" in report.removed
    assert "EXIF" in report.removed
    assert "XMP" in report.removed

    assert b"IPTC payload" not in stripped
    assert b"Exif payload" not in stripped
    assert b"XMP payload" not in stripped
    # 留着的那块图像资源还在，资源段长度已重算
    assert b"caption-ish" in stripped
    (resources_length,) = struct.unpack(">I", stripped[30:34])
    assert resources_length == len(stripped) - 34 - 4 - 2


# ---------- 其他 ----------


def test_unknown_or_broken_formats_never_block_the_caller() -> None:
    payload = b"\x00\x01\x02\x03"

    for name in ("scan.tif", "broken.png", "short.webp", "half.psd"):
        stripped, report = strip_metadata(name, payload)
        assert stripped == payload
        assert report.note


# ---------- P3：扩展 XMP 与方向保留 ----------


def _jpeg_with_extended_xmp() -> bytes:
    """普通 EXIF + 扩展 XMP（xmp/extension/，常带 GPS）的 JPEG。"""
    exif_body = b"Exif\x00\x00" + _tiff_with_personal_data(orientation=1, with_gps=False)
    app0 = (
        b"\xff\xe0"
        + struct.pack(">H", 16)
        + b"JFIF\x00\x01\x02\x00\x00\x01\x00\x01\x00\x00"
    )
    app1 = b"\xff\xe1" + struct.pack(">H", len(exif_body) + 2) + exif_body
    xmp_payload = (
        b"http://ns.adobe.com/xmp/extension/\x00"
        + b"<x:xmpmeta><exif:GPSLatitude>39,54N</exif:GPSLatitude></x:xmpmeta>"
    )
    xmp = b"\xff\xe1" + struct.pack(">H", len(xmp_payload) + 2) + xmp_payload
    sos = b"\xff\xda" + struct.pack(">H", 8) + b"\x01\x01\x00\x00\x3f\x00"
    return b"\xff\xd8" + app0 + app1 + xmp + sos + b"\x12\x34" + b"\xff\xd9"


def test_extended_xmp_is_removed_and_flagged_as_possible_gps() -> None:
    stripped, report = strip_metadata("IMG_0004.jpg", _jpeg_with_extended_xmp())

    assert report.stripped is True
    assert "XMP" in report.removed
    assert report.gps is True  # 扩展 XMP 里带 GPS，整段删除后按"曾含 GPS"登记
    assert b"ns.adobe.com/xmp" not in stripped
    assert b"GPSLatitude" not in stripped
    # 方向是 1（不需要方向段），不会额外插入 APP1
    assert b"ns.adobe.com/xap" not in stripped


def _png_with_orientation(orientation: int) -> bytes:
    ihdr = _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    exif = _png_chunk(b"eXIf", _minimal_tiff(orientation))
    text = _png_chunk(b"tEXt", b"Author\x00someone@example.com")
    idat = _png_chunk(b"IDAT", b"\x78\x9c\x03\x00\x00\x00\x00\x01")
    iend = _png_chunk(b"IEND", b"")
    return b"\x89PNG\r\n\x1a\n" + ihdr + exif + text + idat + iend


def _png_chunks(payload: bytes) -> list[tuple[bytes, bytes]]:
    chunks: list[tuple[bytes, bytes]] = []
    pos = 8
    while pos + 8 <= len(payload):
        (length,) = struct.unpack(">I", payload[pos : pos + 4])
        ctype = payload[pos + 4 : pos + 8]
        data = payload[pos + 8 : pos + 8 + length]
        chunks.append((ctype, data))
        pos += 12 + length
    return chunks


def test_png_keeps_orientation_but_drops_other_exif() -> None:
    stripped, report = strip_metadata("vertical.png", _png_with_orientation(6))

    assert report.stripped is True
    assert "EXIF" in report.removed
    assert "PNG 文本" in report.removed
    assert b"someone@example.com" not in stripped
    assert report.note and "方向标记已保留" in report.note

    chunks = dict(_png_chunks(stripped))
    assert b"eXIf" in chunks
    assert _read_tiff(chunks[b"eXIf"])["orientation"] == 6
    # 其余文本块确实删了；文件结构仍然完整
    assert b"tEXt" not in chunks
    assert list(chunks)[0] == b"IHDR" and list(chunks)[-1] == b"IEND"


def _webp_chunk(fourcc: bytes, data: bytes) -> bytes:
    padding = b"\x00" if len(data) & 1 else b""
    return fourcc + struct.pack("<I", len(data)) + data + padding


def _webp_with_orientation(orientation: int) -> bytes:
    vp8x = _webp_chunk(b"VP8X", bytes([0x08, 0x00, 0x00, 0x00]) + b"\x00" * 6)
    exif = _webp_chunk(b"EXIF", _minimal_tiff(orientation))
    xmp = _webp_chunk(b"XMP ", b"<x:xmpmeta>GPSLatitude</x:xmpmeta>")
    body = vp8x + exif + xmp
    return b"RIFF" + struct.pack("<I", len(body) + 4) + b"WEBP" + body


def test_webp_keeps_orientation_but_drops_xmp() -> None:
    stripped, report = strip_metadata("vertical.webp", _webp_with_orientation(8))

    assert report.stripped is True
    assert "XMP" in report.removed
    assert b"GPSLatitude" not in stripped
    assert report.note and "方向标记已保留" in report.note

    (riff_size,) = struct.unpack("<I", stripped[4:8])
    assert riff_size == len(stripped) - 8
    vp8x_at = stripped.index(b"VP8X") + 8
    assert stripped[vp8x_at] & 0x08  # EXIF 标志位重新置上
    exif_at = stripped.index(b"EXIF")
    (exif_size,) = struct.unpack("<I", stripped[exif_at + 4 : exif_at + 8])
    assert _read_tiff(stripped[exif_at + 8 : exif_at + 8 + exif_size])["orientation"] == 8
