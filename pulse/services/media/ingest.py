"""素材入库（所有者：root）。

一次入库做五件事：

0. 校验来源声明（谁拍的 / 谁给的 / 有没有授权），据此推导 ``license_status``；
1. 校验文件类型与体积，按**原始内容**哈希查重；
2. 剥离元数据（GPS / 设备 / 序列号），照片方向标记保留；
3. 把实拍图片落到素材目录（默认 ``菲美得产品图片/<process>/<sub_process>/``）；
4. 在 ``RAG知识库/图片描述/<process>/<sub_process>/`` 写一份与既有格式一致的描述 MD
   （来源、授权依据、上传人、拍摄时间都写进头部），重建 ``00_汇总索引.md`` 并登记。

视觉识别看到的"要不要人再看一眼"（他人商标 / 客户文件 / 防护缺失）作为 ``review_flags``
一起落盘：**只提示、不阻断入库**，真正的硬门在发布前（``review.assess_publish``）。

工业件铁律（AGENTS.md §3.6）：产品图只能用实拍素材，本模块不接受生成图。
版权铁律（需求 FR-5）：外部素材没有授权依据不得入库——宁可挡住，也不让来路不明的
图带着 ``owned`` 标签流到平台上。
"""

from __future__ import annotations

import hashlib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from pulse.services.media.catalog import (
    SUMMARY_INDEX_NAME,
    MediaAsset,
    asset_id_for,
    is_summary_index_name,
    parse_front_matter,
)
from pulse.services.media.config import (
    ALLOWED_IMAGE_SUFFIXES,
    ALLOWED_VIDEO_SUFFIXES,
    BRAND_NAME,
    LEGACY_LICENSE_STATUS,
    MAX_IMAGE_BYTES,
    MAX_PSD_BYTES,
    MAX_VIDEO_BYTES,
    SOURCE_TYPE_LABELS,
    SOURCE_TYPE_SELF_SHOT,
    STRIP_METADATA_ON_INGEST,
    license_status_for,
    normalize_source_type,
    requires_authorization,
)
from pulse.services.media.ledger import RecallLedger
from pulse.services.media.metadata import MetadataReport, strip_metadata
from pulse.services.media.registry import MediaRegistry
from pulse.services.media.psd import PSD_SUFFIXES
from pulse.services.media.review import (
    REVIEW_SOURCE_MANUAL,
    REVIEW_SOURCE_NONE,
    REVIEW_SOURCE_VISION,
    normalize_keys,
)

#: 删除的素材不直接销毁，先移到这里（与素材库同级），需要时人工找回
TRASH_DIR_NAME = "Pulse回收站"


class UnsupportedMediaError(ValueError):
    """文件类型或体积不符合入库要求。"""


class DuplicateMediaError(ValueError):
    """同一张图（内容哈希一致）已经入库。"""

    def __init__(self, asset_id: str, description_path: str) -> None:
        super().__init__(f"素材已存在：{asset_id}")
        self.asset_id = asset_id
        self.description_path = description_path


class LicenseDeclarationError(ValueError):
    """来源声明不合法，或外部素材缺授权依据（需求 FR-5）。"""


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _one_line(value: object) -> str:
    """把任意文本压成单行并去掉双引号，避免写坏 YAML 风格的头部。"""
    return " ".join(str(value or "").replace('"', "'").split())


def _resolve_license(source_type: str, authorization: str) -> tuple[str, str, str]:
    """校验来源声明并推导许可状态。

    Returns:
        ``(来源, 许可状态, 归一化后的授权依据)``

    Raises:
        LicenseDeclarationError: 来源未知，或外部素材没写授权依据。
    """
    try:
        normalized = normalize_source_type(source_type)
    except ValueError as exc:
        raise LicenseDeclarationError(str(exc)) from exc
    basis = _one_line(authorization)
    if requires_authorization(normalized) and not basis:
        raise LicenseDeclarationError(
            f"来源「{SOURCE_TYPE_LABELS[normalized]}」必须填写授权依据才能入库"
            "（需求 FR-5：外部素材须先人工授权登记；没有凭证就先别入库）"
        )
    return normalized, license_status_for(normalized), basis


def _normalize_name(name: str) -> str:
    """只保留文件名部分，避免路径穿越。"""
    candidate = Path(name.replace("\\", "/")).name.strip()
    if not candidate or candidate in {".", ".."}:
        raise UnsupportedMediaError("文件名不合法")
    return candidate


#: Windows 文件名里不允许出现的字符；品类名落到磁盘上就是目录名，同样不能用
_PATH_PART_FORBIDDEN = frozenset('<>:"/\\|?*')


def _path_part(value: str, label: str) -> str:
    """校验品类 / 子类名是**单一目录名**，避免 ``..`` 把素材写出素材根目录。

    空值合法（库里"人员"这类品类本来就没有子目录），返回空串。
    """
    part = (value or "").strip()
    if not part:
        return ""
    if (
        part in {".", ".."}
        or part != part.rstrip(" .")
        or any(char in _PATH_PART_FORBIDDEN or ord(char) < 32 for char in part)
    ):
        raise UnsupportedMediaError(
            f"{label} 不合法：{value!r}（只能是目录名，不能带路径分隔符或 ..）"
        )
    return part


class MediaIngestor:
    """把实拍图片与实拍视频加入 RAG 素材库。"""

    def __init__(
        self,
        *,
        rag_root: str | Path,
        media_root: str | Path,
        registry: MediaRegistry,
        brand: str = BRAND_NAME,
        max_bytes: int = MAX_IMAGE_BYTES,
        ledger: RecallLedger | None = None,
    ) -> None:
        self.rag_root = Path(rag_root)
        self.media_root = Path(media_root)
        self.registry = registry
        self.brand = brand
        self.max_bytes = max_bytes
        #: 召回冷却台账（可选）。素材换 id / 被删时必须通知它：
        #: 否则台账里留下指向空素材的记录，冷却期变成"永远冷却一个不存在的 id"。
        self.ledger = ledger

    # ---------- 对外入口 ----------
    def add_media(
        self,
        *,
        file_name: str,
        process: str,
        sub_process: str,
        data: bytes | None = None,
        source_path: str | Path | None = None,
        keywords: tuple[str, ...] = (),
        summary: str = "",
        details: str = "",
        added_at: datetime | None = None,
        source_type: str = SOURCE_TYPE_SELF_SHOT,
        authorization: str = "",
        uploaded_by: str = "",
        review_flags: Iterable[str] | Mapping[str, Any] | None = None,
        review_source: str = "",
    ) -> MediaAsset:
        """入库一份实拍素材（图片或视频）并返回素材记录。

        ``source_type`` 是必填语义的来源声明（默认自己拍摄）：它决定
        ``license_status``。客户提供 / 付费图库 / 其他来源必须同时给出
        ``authorization``（授权依据），否则拒绝入库（需求 FR-5）。

        ``review_flags`` 是视觉识别给出的复核提示（face / third_party_mark /
        customer_doc），**不影响能否入库**，只写进描述供发布前审核与人工复核。

        Raises:
            LicenseDeclarationError: 来源未知，或外部素材没写授权依据。
            UnsupportedMediaError: 格式不支持、体积超限或文件为空。
            DuplicateMediaError: 同一内容已入库，或同名描述已存在。
        """
        safe_name = _normalize_name(file_name)
        suffix = Path(safe_name).suffix.lower()
        is_video = suffix in ALLOWED_VIDEO_SUFFIXES
        if not is_video and suffix not in ALLOWED_IMAGE_SUFFIXES:
            raise UnsupportedMediaError(
                f"不支持的素材格式：{suffix or '未知'}"
                f"（图片支持 {'/'.join(sorted(ALLOWED_IMAGE_SUFFIXES))}，"
                f"视频支持 {'/'.join(sorted(ALLOWED_VIDEO_SUFFIXES))}）"
            )
        # sub_process 可以为空：库里"人员"这类品类本来就没有子目录
        if not process:
            raise UnsupportedMediaError("必须指定 process（品类）")
        # 先看声明再动磁盘：授权没写清楚的图，一张字节都不该落库
        declared_type, license_status, basis = _resolve_license(source_type, authorization)
        uploader = _one_line(uploaded_by)
        flags = normalize_keys(review_flags)
        source = str(review_source or "").strip().lower() or (
            REVIEW_SOURCE_MANUAL if flags else REVIEW_SOURCE_NONE
        )
        if source not in {REVIEW_SOURCE_VISION, REVIEW_SOURCE_MANUAL, REVIEW_SOURCE_NONE}:
            source = REVIEW_SOURCE_MANUAL if flags else REVIEW_SOURCE_NONE

        payload = self._read_payload(data, source_path, suffix=suffix)
        # 查重按**原始内容**的哈希：既有登记表里存的是原图哈希，剥离后再算会让同一张图
        # 在"再传一次"时躲过查重，白白多出一份重复素材
        content_hash = hashlib.sha256(payload).hexdigest()
        existing = self.registry.find_by_hash(content_hash)
        if existing:
            raise DuplicateMediaError(str(existing.get("asset_id")), str(existing.get("source_path")))

        stripped, metadata = (
            strip_metadata(safe_name, payload)
            if STRIP_METADATA_ON_INGEST
            else (payload, MetadataReport())
        )

        stamp = added_at or datetime.now(timezone.utc)
        process = _path_part(process, "process")
        sub_process = _path_part(sub_process, "sub_process")
        media_dir = self.media_root / process / sub_process
        rag_dir = self.rag_root / process / sub_process

        target_image = media_dir / safe_name
        # 视频描述的命名沿用库里既有约定：<文件名带扩展>.md（如 1.mp4.md）
        description_path = rag_dir / (
            f"{safe_name}.md" if is_video else f"{Path(safe_name).stem}.md"
        )
        # 先查冲突再落盘：既有素材（老图）不在登记表里，光靠内容哈希查不出来。
        # 一旦先写图再报错，原来那份原图/描述就已经被覆盖——不可逆的数据损失。
        if target_image.exists():
            raise DuplicateMediaError(
                f"同名素材已存在，拒绝覆盖：{safe_name}", str(target_image)
            )
        if description_path.exists():
            raise DuplicateMediaError(
                f"同名描述已存在，拒绝覆盖：{description_path.name}", str(description_path)
            )
        media_dir.mkdir(parents=True, exist_ok=True)
        rag_dir.mkdir(parents=True, exist_ok=True)
        target_image.write_bytes(stripped)
        description_path.write_text(
            self._render_description(
                file_name=safe_name,
                image_path=target_image,
                process=process,
                sub_process=sub_process,
                keywords=keywords,
                summary=summary,
                details=details,
                content_type="视频描述" if is_video else "图片描述",
                added_at=stamp,
                source_type=declared_type,
                license_status=license_status,
                authorization=basis,
                uploaded_by=uploader,
                shooting_time=metadata.captured_at,
                metadata_stripped=metadata.stripped,
                metadata_note=metadata.note,
                review_flags=flags,
                review_source=source,
            ),
            encoding="utf-8",
        )
        self.rebuild_index(rag_dir, process=process, sub_process=sub_process)

        relative = description_path.relative_to(self.rag_root).as_posix()
        asset_id = asset_id_for(relative)
        self.registry.add(
            asset_id,
            added_at=stamp,
            file_name=safe_name,
            process=process,
            sub_process=sub_process,
            source_path=str(target_image),
            brand=self.brand,
            content_hash=content_hash,
            source_type=declared_type,
            license_status=license_status,
            authorization=basis,
            uploaded_by=uploader,
            metadata_stripped=metadata.stripped,
            review_flags=flags,
        )
        return MediaAsset(
            asset_id=asset_id,
            file_name=safe_name,
            process=process,
            sub_process=sub_process,
            source_path=str(target_image),
            description_path=str(description_path),
            summary=summary or safe_name,
            keywords=tuple(keywords),
            added_at=stamp,
            is_legacy=False,
            brand=self.brand,
            source_type=declared_type,
            license_status=license_status,
            license_recorded=True,
            authorization=basis,
            uploaded_by=uploader,
            shooting_time=metadata.captured_at,
            metadata_stripped=metadata.stripped,
            metadata_note=metadata.note,
            review_flags=flags,
            review_source=source,
        )

    def add_image(self, **kwargs: Any) -> MediaAsset:
        """兼容旧调用名：内部就是 ``add_media``（图片与视频同一入口）。"""
        return self.add_media(**kwargs)

    # ---------- 内部实现 ----------
    def _read_payload(
        self, data: bytes | None, source_path: str | Path | None, *, suffix: str = ""
    ) -> bytes:
        if data is not None:
            payload = data
        elif source_path is not None:
            payload = Path(source_path).read_bytes()
        else:
            raise UnsupportedMediaError("必须提供 data 或 source_path")
        if not payload:
            raise UnsupportedMediaError("空文件")
        # 设计稿（PSD/PSB）比实拍图大得多，单独给上限；视频也远比图片大，
        # 不能拿 MAX_IMAGE_BYTES 卡（MAX_VIDEO_BYTES 定义了却一直没用）。
        if suffix in PSD_SUFFIXES:
            limit = MAX_PSD_BYTES
        elif suffix in ALLOWED_VIDEO_SUFFIXES:
            limit = MAX_VIDEO_BYTES
        else:
            limit = self.max_bytes
        if len(payload) > limit:
            raise UnsupportedMediaError(
                f"文件超过上限 {limit // (1024 * 1024)} MB（{suffix or '该格式'}）"
            )
        return payload

    def _render_description(
        self,
        *,
        file_name: str,
        image_path: Path,
        process: str,
        sub_process: str,
        keywords: tuple[str, ...],
        summary: str,
        details: str,
        added_at: datetime,
        content_type: str = "图片描述",
        source_type: str = SOURCE_TYPE_SELF_SHOT,
        license_status: str = LEGACY_LICENSE_STATUS,
        authorization: str = "",
        uploaded_by: str = "",
        shooting_time: str = "",
        metadata_stripped: bool = False,
        metadata_note: str = "",
        review_flags: tuple[str, ...] = (),
        review_source: str = "",
    ) -> str:
        # 关键词里可能出现英寸符号（1/2"）或反斜杠，未转义会把整行 YAML 写坏
        keyword_text = ", ".join(_quote_keyword(item) for item in keywords)
        heading = summary or f"{file_name} 实拍素材"
        body = details or "本图为新入库实拍素材，尚未补充细节说明。"
        # 溯源字段必须落盘：图发出去被问"哪来的、谁授权的"，答案要在这份描述里，
        # 而不是在某个人脑子里（报告 §8.1）。
        provenance = f'source_type: "{_one_line(source_type)}"\n'
        # 许可状态 / 授权依据 / 上传人只有确实登记过才写回。老素材本来没有这几行，
        # 若编辑一次摘要就补上 `license_status: "owned"`，等于把"来源未核实"洗成
        # "自有素材"——而这恰恰是事后追溯最需要区分的两种状态。
        if license_status:
            provenance += f'license_status: "{_one_line(license_status)}"\n'
        if authorization:
            provenance += f'authorization: "{_one_line(authorization)}"\n'
        if uploaded_by:
            provenance += f'uploaded_by: "{_one_line(uploaded_by)}"\n'
        if shooting_time:
            provenance += f'shooting_time: "{_one_line(shooting_time)}"\n'
        provenance += f"metadata_stripped: {'true' if metadata_stripped else 'false'}\n"
        if metadata_note:
            provenance += f"metadata_note: {_quote_keyword(metadata_note)}\n"
        # 复核提示同样落盘：发布前要按它拦/提示，不能只活在这次上传的内存里
        flag_text = ", ".join(f'"{key}"' for key in normalize_keys(review_flags))
        provenance += f"review_flags: [{flag_text}]\n"
        provenance += f'review_source: "{_one_line(review_source)}"\n'
        return (
            "---\n"
            f'source_file: "{file_name}"\n'
            f'source_path: "{image_path.as_posix()}"\n'
            f'process: "{process}"\n'
            f'sub_process: "{sub_process}"\n'
            f'content_type: "{content_type}"\n'
            f"keywords: [{keyword_text}]\n"
            f'added_at: "{_iso(added_at)}"\n'
            f'brand: "{self.brand}"\n'
            f"{provenance}"
            "---\n\n"
            f"# {file_name} {content_type}\n\n"
            f"## {heading}\n\n"
            f"{body}\n"
        )

    def rebuild_index(
        self, rag_dir: Path, *, process: str | None = None, sub_process: str | None = None
    ) -> Path:
        """按目录内描述文件重建 ``00_汇总索引.md``。

        品类显式传入：没有子类的品类（如 ``人员``）用目录名反推会推错。
        """
        rows: list[tuple[str, str, str]] = []
        images = 0
        videos = 0
        for path in sorted(rag_dir.glob("*.md")):
            if is_summary_index_name(path.name):
                continue
            header, body = parse_front_matter(path.read_text(encoding="utf-8"))
            source_file = str(header.get("source_file") or path.stem)
            suffix = Path(source_file).suffix.lower()
            if suffix in ALLOWED_VIDEO_SUFFIXES:
                videos += 1
            else:
                images += 1
            rows.append((source_file, path.name, _first_line(body)))
        process = process if process is not None else rag_dir.parent.name
        sub_process = sub_process if sub_process is not None else rag_dir.name
        category = f"{process}/{sub_process}" if sub_process else process
        media_dir = self.media_root.joinpath(process, sub_process) if sub_process else (
            self.media_root / process
        )
        lines = [
            "---",
            f'source_folder: "{media_dir.as_posix()}"',
            f'process: "{process}"',
            f'sub_process: "{sub_process}"',
            'content_type: "汇总索引"',
            f"total_files: {len(rows)}",
            "---",
            "",
            f"# {category} 图片描述汇总索引",
            "",
            f"本目录存放“{category}”下全部 {len(rows)} 个媒体文件的 RAG 文字描述"
            f"（图片 {images} 张、视频 {videos} 个）。视频文件的描述以 `<文件名带扩展>.md` 命名（如 `1.mp4.md`）。"
            "内容概览如下：",
            "",
            "| 序号 | 源文件 | 描述文件 | 内容概要 |",
            "|------|--------|----------|----------|",
        ]
        for index, (source_file, description, summary) in enumerate(rows, start=1):
            lines.append(f"| {index} | {source_file} | {description} | {summary} |")
        lines.append("")
        target = rag_dir / SUMMARY_INDEX_NAME
        target.write_text("\n".join(lines), encoding="utf-8")
        return target

    def copy_from_directory(self, source_dir: str | Path) -> list[MediaAsset]:
        """批量导入一个目录下的实拍图（跳过不支持格式）。"""
        created: list[MediaAsset] = []
        root = Path(source_dir)
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in ALLOWED_IMAGE_SUFFIXES:
                continue
            try:
                created.append(
                    self.add_image(
                        file_name=path.name,
                        process=path.parent.parent.name or root.name,
                        sub_process=path.parent.name,
                        source_path=path,
                    )
                )
            except (DuplicateMediaError, UnsupportedMediaError):
                continue
        return created

    # ---------- 改：编辑描述 / 换品类 ----------

    def update_description(
        self,
        asset: MediaAsset,
        *,
        summary: str | None = None,
        details: str | None = None,
        keywords: tuple[str, ...] | None = None,
    ) -> MediaAsset:
        """改写描述文件的摘要 / 细节 / 关键词；文件位置和 asset_id 不变。

        ``None`` 表示"这一项不动"，所以只想改关键词时不用把摘要重抄一遍。
        """
        path = Path(asset.description_path)
        if not path.is_file():
            raise UnsupportedMediaError("描述文件不存在，无法编辑")
        header, body = parse_front_matter(path.read_text(encoding="utf-8"))
        new_summary = asset.summary if summary is None else summary.strip()
        new_details = description_details(body) if details is None else details.strip()
        new_keywords = (
            tuple(asset.keywords)
            if keywords is None
            else tuple(str(item).strip() for item in keywords if str(item).strip())
        )
        text = self._render_description(
            file_name=asset.file_name,
            image_path=Path(str(header.get("source_path") or asset.source_path)),
            process=asset.process,
            sub_process=asset.sub_process,
            keywords=new_keywords,
            summary=new_summary,
            details=new_details,
            content_type=str(
                header.get("content_type")
                or ("视频描述" if asset.is_video else "图片描述")
            ),
            added_at=asset.added_at or _parse_added_at(header) or datetime.now(timezone.utc),
            **_provenance(header, asset),
        )
        path.write_text(text, encoding="utf-8")
        self.rebuild_index(path.parent, process=asset.process, sub_process=asset.sub_process)
        provenance = _provenance(header, asset)
        return MediaAsset(
            asset_id=asset.asset_id,
            file_name=asset.file_name,
            process=asset.process,
            sub_process=asset.sub_process,
            source_path=str(header.get("source_path") or asset.source_path),
            description_path=asset.description_path,
            summary=new_summary or asset.file_name,
            keywords=new_keywords,
            added_at=asset.added_at,
            is_legacy=asset.is_legacy,
            brand=self.brand,
            source_type=provenance["source_type"],
            license_status=provenance["license_status"] or LEGACY_LICENSE_STATUS,
            license_recorded=asset.license_recorded or bool(header.get("license_status")),
            authorization=provenance["authorization"],
            uploaded_by=provenance["uploaded_by"],
            shooting_time=provenance["shooting_time"],
            metadata_stripped=provenance["metadata_stripped"],
            metadata_note=provenance["metadata_note"],
            review_flags=provenance["review_flags"],
            review_source=provenance["review_source"],
        )

    def move_asset(self, asset: MediaAsset, *, process: str, sub_process: str) -> MediaAsset:
        """把素材挪到另一个品类/子类（文件名不变，描述与实拍图一起搬）。"""
        target_process = _path_part(process, "process")
        target_sub = _path_part(sub_process, "sub_process")
        if not target_process:
            raise UnsupportedMediaError("必须指定 process（品类）")
        if (target_process, target_sub) == (asset.process, asset.sub_process):
            return asset
        desc_src = Path(asset.description_path)
        media_src = Path(asset.source_path)
        if not desc_src.is_file():
            raise UnsupportedMediaError("描述文件不存在，无法移动")
        media_dir = (
            self.media_root.joinpath(target_process, target_sub)
            if target_sub
            else self.media_root / target_process
        )
        rag_dir = (
            self.rag_root.joinpath(target_process, target_sub)
            if target_sub
            else self.rag_root / target_process
        )
        media_dir.mkdir(parents=True, exist_ok=True)
        rag_dir.mkdir(parents=True, exist_ok=True)
        media_dst = media_dir / asset.file_name
        desc_dst = rag_dir / desc_src.name
        if media_dst.exists() and media_dst.resolve() != media_src.resolve():
            raise DuplicateMediaError(f"目标品类里已有同名素材：{asset.file_name}", str(media_dst))
        if desc_dst.exists() and desc_dst.resolve() != desc_src.resolve():
            raise DuplicateMediaError(f"目标品类里已有同名描述：{desc_dst.name}", str(desc_dst))

        header, body = parse_front_matter(desc_src.read_text(encoding="utf-8"))
        if media_src.is_file():
            shutil.move(str(media_src), str(media_dst))
        desc_dst.write_text(
            self._render_description(
                file_name=asset.file_name,
                image_path=media_dst,
                process=target_process,
                sub_process=target_sub,
                keywords=asset.keywords,
                summary=asset.summary,
                details=description_details(body),
                content_type=str(
                    header.get("content_type")
                    or ("视频描述" if asset.is_video else "图片描述")
                ),
                added_at=asset.added_at
                or _parse_added_at(header)
                or datetime.now(timezone.utc),
                **_provenance(header, asset),
            ),
            encoding="utf-8",
        )
        if desc_dst.resolve() != desc_src.resolve():
            desc_src.unlink()
        self.rebuild_index(desc_src.parent, process=asset.process, sub_process=asset.sub_process)
        self.rebuild_index(rag_dir, process=target_process, sub_process=target_sub)

        new_id = asset_id_for(desc_dst.relative_to(self.rag_root).as_posix())
        if new_id != asset.asset_id:
            self.registry.rename(
                asset.asset_id,
                new_id,
                file_name=asset.file_name,
                process=target_process,
                sub_process=target_sub,
                source_path=str(media_dst),
            )
            # 换品类会换 asset_id：冷却台账必须跟着改挂，否则旧 id 的冷却记录成了孤儿
            self._notify_ledger_rename(asset.asset_id, new_id)
        provenance = _provenance(header, asset)
        return MediaAsset(
            asset_id=new_id,
            file_name=asset.file_name,
            process=target_process,
            sub_process=target_sub,
            source_path=str(media_dst),
            description_path=str(desc_dst),
            summary=asset.summary,
            keywords=asset.keywords,
            added_at=asset.added_at,
            is_legacy=asset.is_legacy,
            brand=self.brand,
            source_type=provenance["source_type"],
            license_status=provenance["license_status"] or LEGACY_LICENSE_STATUS,
            license_recorded=asset.license_recorded or bool(header.get("license_status")),
            authorization=provenance["authorization"],
            uploaded_by=provenance["uploaded_by"],
            shooting_time=provenance["shooting_time"],
            metadata_stripped=provenance["metadata_stripped"],
            metadata_note=provenance["metadata_note"],
            review_flags=provenance["review_flags"],
            review_source=provenance["review_source"],
        )

    # ---------- 删：移入回收站 ----------

    def delete_asset(self, asset: MediaAsset) -> Path:
        """删除素材：实拍图与描述一起移入回收站，并把登记表里的一条清掉。

        不直接物理删除——误删的图还能从 ``Pulse回收站`` 里手工找回。
        """
        trash_root = self.media_root.parent / TRASH_DIR_NAME
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        trash = trash_root / f"{stamp}_{asset.asset_id}"
        suffix = 1
        while trash.exists():
            trash = trash_root / f"{stamp}_{asset.asset_id}_{suffix}"
            suffix += 1
        trash.mkdir(parents=True)

        media = Path(asset.source_path)
        desc = Path(asset.description_path)
        moved: dict[str, str] = {}
        if media.is_file():
            target = trash / media.name
            shutil.move(str(media), str(target))
            moved["media"] = str(target)
        if desc.is_file():
            target = trash / f"description_{desc.name}"
            shutil.move(str(desc), str(target))
            moved["description"] = str(target)
        meta = {
            "asset_id": asset.asset_id,
            "file_name": asset.file_name,
            "category": asset.category,
            "deleted_at": datetime.now(timezone.utc).isoformat(),
            "original": {
                "media": str(media),
                "description": str(desc),
            },
            "moved": moved,
        }
        (trash / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self.registry.remove(asset.asset_id)
        # 素材没了，冷却记录也不该再留着（否则台账里挂着查不到的 id）
        self._notify_ledger_forget(asset.asset_id)
        if desc.parent.is_dir():
            self.rebuild_index(desc.parent, process=asset.process, sub_process=asset.sub_process)
        return trash

    def _notify_ledger_rename(self, old_id: str, new_id: str) -> None:
        """把召回冷却台账里的旧 id 改挂到新 id（没接台账时什么也不做）。"""
        if self.ledger is None or not old_id or not new_id or old_id == new_id:
            return
        self.ledger.rename_asset(old_id, new_id, brand=self.brand)

    def _notify_ledger_forget(self, asset_id: str) -> None:
        """素材被删时清掉它的冷却记录（没接台账时什么也不做）。"""
        if self.ledger is None or not asset_id:
            return
        self.ledger.forget(asset_id, brand=self.brand)


def description_details(body: str) -> str:
    """取描述正文里「细节说明」部分（去掉一级标题与摘要小标题）。

    编辑面板要把细节单独放在一个多行框里，所以这里必须把标题行剥掉，
    否则每保存一次就会多套一层标题。
    """
    lines: list[str] = []
    seen_title = False
    seen_heading = False
    for line in body.splitlines():
        stripped = line.strip()
        if not seen_title and stripped.startswith("# ") and not stripped.startswith("## "):
            seen_title = True
            continue
        if not seen_heading and stripped.startswith("## "):
            seen_heading = True
            continue
        lines.append(line)
    return "\n".join(lines).strip()


def _parse_added_at(header: dict[str, Any]) -> datetime | None:
    raw = header.get("added_at")
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw))
    except ValueError:
        return None


def _quote_keyword(value: str) -> str:
    """把关键词写成安全的 YAML 双引号标量。

    英寸符号（1/2"）、反斜杠、换行不处理的话，会把 ``keywords: [...]`` 整行写坏，
    后面所有素材的解析都会连坐。
    """
    text = " ".join(str(value or "").split())
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _provenance(header: dict[str, Any], asset: MediaAsset) -> dict[str, Any]:
    """从描述头部读回来源/授权字段（编辑描述、换品类时必须原样带上）。

    编辑面板每次保存都是整份重写描述；如果不把溯源字段读回来再写回去，
    改一次摘要就会把"谁授权、谁上传的"洗掉——那正是事后追溯最需要的那一行。
    头部缺字段时回退到素材对象——**但只在该素材确实登记过时**。老素材（没有
    `license_status` 字段）保持"未登记"，不拿 `LEGACY_LICENSE_STATUS` 冒充登记过。
    """
    recorded = bool(str(header.get("license_status") or "").strip()) or asset.license_recorded
    license_status = str(header.get("license_status") or "").strip()
    if not license_status and recorded:
        license_status = asset.license_status
    stripped = str(header.get("metadata_stripped") or "").strip().lower() == "true"
    return {
        "source_type": str(header.get("source_type") or asset.source_type),
        "license_status": license_status,
        "authorization": str(header.get("authorization") or asset.authorization),
        "uploaded_by": str(header.get("uploaded_by") or asset.uploaded_by),
        "shooting_time": str(header.get("shooting_time") or asset.shooting_time),
        "metadata_stripped": stripped or asset.metadata_stripped,
        "metadata_note": str(header.get("metadata_note") or asset.metadata_note),
        "review_flags": normalize_keys(header.get("review_flags")) or normalize_keys(asset.review_flags),
        "review_source": str(header.get("review_source") or asset.review_source),
    }


def _first_line(body: str) -> str:
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("## "):
            return stripped[3:].strip().replace("|", "/")[:120]
    for line in body.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return stripped.replace("|", "/")[:120]
    return ""
