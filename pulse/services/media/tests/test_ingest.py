"""入库测试：描述与索引生成、登记表、查重、路径安全。"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from pulse.services.media.catalog import load_catalog
from pulse.services.media.ingest import (
    DuplicateMediaError,
    LicenseDeclarationError,
    MediaIngestor,
    UnsupportedMediaError,
)
from pulse.services.media.ledger import RecallLedger
from pulse.services.media.registry import MediaRegistry

NOW = datetime(2026, 9, 11, 8, 0, tzinfo=timezone.utc)
JPEG = b"\xff\xd8\xff\xe0" + b"pulse-test-image" * 4
# 结构合法的"干净"JPEG：没有 EXIF，剥离器能正常走完（stripped=True）
CLEAN_JPEG = b"\xff\xd8\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00\x11\x22\xff\xd9"


def make_ingestor(tmp_path, *, max_bytes: int | None = None) -> MediaIngestor:
    rag_root = tmp_path / "RAG知识库" / "图片描述"
    media_root = tmp_path / "菲美得产品图片"
    registry = MediaRegistry(rag_root / "_媒体登记表.json")
    kwargs = {"max_bytes": max_bytes} if max_bytes is not None else {}
    return MediaIngestor(
        rag_root=rag_root, media_root=media_root, registry=registry, **kwargs
    )


def test_add_image_writes_description_index_and_registry(tmp_path) -> None:
    ingestor = make_ingestor(tmp_path)
    asset = ingestor.add_image(
        file_name="IMG_NEW.jpg",
        process="加工件",
        sub_process="机床件",
        data=JPEG,
        keywords=("机床床身", "灰口铸铁"),
        summary="新入库的机床床身实拍",
        details="表面已喷防锈底漆。",
        added_at=NOW,
    )
    assert asset.is_legacy is False
    image_path = tmp_path / "菲美得产品图片" / "加工件" / "机床件" / "IMG_NEW.jpg"
    assert image_path.read_bytes() == JPEG
    description = asset.description_path
    text = __import__("pathlib").Path(description).read_text(encoding="utf-8")
    assert 'keywords: ["机床床身", "灰口铸铁"]' in text
    assert 'brand: "沧州菲美得"' in text
    index = tmp_path / "RAG知识库" / "图片描述" / "加工件" / "机床件" / "00_汇总索引.md"
    assert "| 1 | IMG_NEW.jpg |" in index.read_text(encoding="utf-8")
    catalog = load_catalog(tmp_path / "RAG知识库" / "图片描述", ingestor.registry)
    assert len(catalog) == 1
    assert catalog[0].asset_id == asset.asset_id
    assert catalog[0].is_legacy is False


def test_psd_ingest_uses_its_own_size_limit_and_image_naming(tmp_path) -> None:
    """PSD 走图片白名单，但体积上限单独放宽（设计稿动辄上百 MB）。"""
    from pulse.services.media.tests.test_psd import build_psd, rgb_planes

    psd = build_psd(rgb_planes(6, 4), width=6, height=4)
    assert len(psd) > 64, "样例要明显大于下面给的实拍图上限"
    ingestor = make_ingestor(tmp_path, max_bytes=64)
    asset = ingestor.add_image(
        file_name="菲美得海报.psd",
        process="生产流程",
        sub_process="黄模",
        data=psd,
        summary="设计稿：黄模工序海报",
        added_at=NOW,
    )
    assert asset.file_name == "菲美得海报.psd"
    # 图片描述命名规则：去扩展名（视频才带扩展名）
    assert asset.description_path.endswith("菲美得海报.md")
    text = __import__("pathlib").Path(asset.description_path).read_text(encoding="utf-8")
    assert 'source_file: "菲美得海报.psd"' in text
    assert 'content_type: "图片描述"' in text

    # 同样的体积限制对实拍图仍然生效
    with pytest.raises(UnsupportedMediaError):
        ingestor.add_image(
            file_name="too-big.jpg",
            process="生产流程",
            sub_process="黄模",
            data=b"\xff\xd8" + b"x" * 200,
            added_at=NOW,
        )


def test_duplicate_content_is_rejected(tmp_path) -> None:
    ingestor = make_ingestor(tmp_path)
    ingestor.add_image(
        file_name="IMG_A.jpg", process="铸件", sub_process="阀体", data=JPEG, added_at=NOW
    )
    with pytest.raises(DuplicateMediaError):
        ingestor.add_image(
            file_name="IMG_B.jpg", process="铸件", sub_process="阀体", data=JPEG, added_at=NOW
        )


def test_unsupported_suffix_is_rejected(tmp_path) -> None:
    ingestor = make_ingestor(tmp_path)
    with pytest.raises(UnsupportedMediaError):
        ingestor.add_image(
            file_name="notes.txt", process="铸件", sub_process="阀体", data=b"hello"
        )


def test_missing_process_is_rejected_but_sub_process_is_optional(tmp_path) -> None:
    """品类必填；子类可空——库里"人员"这类品类本来就没有子目录。"""
    ingestor = make_ingestor(tmp_path)
    with pytest.raises(UnsupportedMediaError):
        ingestor.add_image(file_name="a.jpg", process="", sub_process="", data=JPEG)

    asset = ingestor.add_image(
        file_name="IMG_STAFF.jpg",
        process="人员",
        sub_process="",
        data=JPEG,
        summary="车间人员合影",
        added_at=NOW,
    )
    assert asset.category == "人员"
    assert (tmp_path / "RAG知识库" / "图片描述" / "人员" / "IMG_STAFF.md").is_file()
    index = (tmp_path / "RAG知识库" / "图片描述" / "人员" / "00_汇总索引.md").read_text(
        encoding="utf-8"
    )
    # 索引里的品类不能被目录名反推成"图片描述/人员"
    assert '# 人员 图片描述汇总索引' in index
    assert 'process: "人员"' in index


def test_file_name_is_sanitized(tmp_path) -> None:
    ingestor = make_ingestor(tmp_path)
    asset = ingestor.add_image(
        file_name="../../evil.jpg",
        process="铸件",
        sub_process="阀体",
        data=JPEG,
        added_at=NOW,
    )
    assert asset.file_name == "evil.jpg"
    assert (tmp_path / "菲美得产品图片" / "铸件" / "阀体" / "evil.jpg").is_file()


def test_empty_and_oversized_payload_rejected(tmp_path) -> None:
    ingestor = make_ingestor(tmp_path)
    with pytest.raises(UnsupportedMediaError):
        ingestor.add_image(file_name="a.jpg", process="铸件", sub_process="阀体", data=b"")
    small = make_ingestor(tmp_path / "small", max_bytes=8)
    with pytest.raises(UnsupportedMediaError):
        small.add_image(
            file_name="b.jpg", process="铸件", sub_process="阀体", data=b"x" * 64
        )


def test_rebuild_index_counts_images(tmp_path) -> None:
    ingestor = make_ingestor(tmp_path)
    ingestor.add_image(
        file_name="IMG_1.jpg", process="厂区_场景", sub_process="厂房", data=JPEG, added_at=NOW
    )
    ingestor.add_image(
        file_name="IMG_2.jpg", process="厂区_场景", sub_process="厂房", data=JPEG + b"2",
        added_at=NOW,
    )
    index = tmp_path / "RAG知识库" / "图片描述" / "厂区_场景" / "厂房" / "00_汇总索引.md"
    text = index.read_text(encoding="utf-8")
    assert "全部 2 个媒体文件" in text
    assert "图片 2 张、视频 0 个" in text


# ---------- 视频入库 ----------


def test_video_is_accepted_and_named_like_the_existing_library(tmp_path) -> None:
    """库里视频描述一律叫 `<文件名带扩展>.md`（如 1.mp4.md），新入库必须照这个约定。"""
    ingestor = make_ingestor(tmp_path)
    asset = ingestor.add_media(
        file_name="pour.mp4",
        process="生产流程",
        sub_process="发泡",
        data=b"\x00\x00\x00\x18ftypmp42fake-video-bytes",
        summary="浇铸区连续画面",
        keywords=("浇铸", "连续拍摄"),
        added_at=NOW,
    )
    assert asset.is_video is True
    assert asset.kind == "video"
    description = tmp_path / "RAG知识库" / "图片描述" / "生产流程" / "发泡" / "pour.mp4.md"
    assert description.is_file(), "视频描述应当是 <文件名>.mp4.md"
    text = description.read_text(encoding="utf-8")
    assert 'content_type: "视频描述"' in text
    assert (tmp_path / "菲美得产品图片" / "生产流程" / "发泡" / "pour.mp4").is_file()


def test_video_counts_in_index_and_not_in_image_capacity(tmp_path) -> None:
    ingestor = make_ingestor(tmp_path)
    ingestor.add_media(
        file_name="IMG_A.jpg", process="厂区_场景", sub_process="厂房", data=JPEG, added_at=NOW
    )
    ingestor.add_media(
        file_name="clip.mp4",
        process="厂区_场景",
        sub_process="厂房",
        data=b"\x00\x00\x00\x18ftypmp42clip",
        added_at=NOW,
    )
    index = tmp_path / "RAG知识库" / "图片描述" / "厂区_场景" / "厂房" / "00_汇总索引.md"
    text = index.read_text(encoding="utf-8")
    assert "全部 2 个媒体文件" in text
    assert "图片 1 张、视频 1 个" in text


def test_add_image_alias_still_works(tmp_path) -> None:
    """旧调用名保留，避免历史代码与测试一起返工。"""
    ingestor = make_ingestor(tmp_path)
    asset = ingestor.add_image(
        file_name="IMG_ALIAS.jpg",
        process="厂区_场景",
        sub_process="厂房",
        data=JPEG,
        added_at=NOW,
    )
    assert asset.file_name == "IMG_ALIAS.jpg"


def test_unsupported_video_suffix_is_rejected(tmp_path) -> None:
    ingestor = make_ingestor(tmp_path)
    with pytest.raises(UnsupportedMediaError, match="不支持的素材格式"):
        ingestor.add_media(
            file_name="movie.rmvb", process="厂区_场景", sub_process="厂房", data=b"x" * 32
        )


def test_existing_description_is_never_overwritten(tmp_path) -> None:
    """既有素材（老图）不在登记表里，光靠内容哈希查不出来；
    同名描述被覆盖是不可逆的数据损失，必须拒绝。"""
    ingestor = make_ingestor(tmp_path)
    folder = tmp_path / "RAG知识库" / "图片描述" / "铸件" / "阀体"
    folder.mkdir(parents=True, exist_ok=True)
    legacy = folder / "IMG_1706.md"
    legacy.write_text("老图原有的描述，绝不能被覆盖", encoding="utf-8")

    with pytest.raises(DuplicateMediaError, match="拒绝覆盖"):
        ingestor.add_media(
            file_name="IMG_1706.jpg",
            process="铸件",
            sub_process="阀体",
            data=JPEG + b"different-content",
            added_at=NOW,
        )
    assert legacy.read_text(encoding="utf-8") == "老图原有的描述，绝不能被覆盖"
    # 冲突要在落盘之前拦下：新图一个字节都不能写进素材目录
    assert not (tmp_path / "菲美得产品图片" / "铸件" / "阀体" / "IMG_1706.jpg").exists()


def test_same_name_photo_is_never_overwritten(tmp_path) -> None:
    """老图同名再传：登记表里没有它，但磁盘上有——先拦下，不能覆盖成新图。"""
    ingestor = make_ingestor(tmp_path)
    folder = tmp_path / "菲美得产品图片" / "铸件" / "阀体"
    folder.mkdir(parents=True, exist_ok=True)
    legacy_photo = folder / "IMG_1707.jpg"
    legacy_photo.write_bytes(JPEG)

    with pytest.raises(DuplicateMediaError, match="同名素材已存在"):
        ingestor.add_media(
            file_name="IMG_1707.jpg",
            process="铸件",
            sub_process="阀体",
            data=JPEG + b"different-content",
            added_at=NOW,
        )
    assert legacy_photo.read_bytes() == JPEG


@pytest.mark.parametrize(
    "process, sub_process",
    [
        ("../逃逸", ""),
        ("铸件", "../../逃逸"),
        ("铸件", ".."),
        ("a/b", ""),
        ("a\\b", ""),
    ],
)
def test_category_names_cannot_escape_the_media_root(tmp_path, process, sub_process) -> None:
    """品类/子类是目录名，不能带路径分隔符或 ..，否则会把素材写出素材根目录。"""
    ingestor = make_ingestor(tmp_path)
    with pytest.raises(UnsupportedMediaError, match="不合法"):
        ingestor.add_media(
            file_name="IMG_ESCAPE.jpg",
            process=process,
            sub_process=sub_process,
            data=JPEG,
            added_at=NOW,
        )
    assert not (tmp_path / "逃逸").exists()


# ---------- 来源声明与授权溯源（需求 FR-5） ----------


def test_default_source_is_self_shot_and_stays_owned(tmp_path) -> None:
    ingestor = make_ingestor(tmp_path)
    asset = ingestor.add_image(
        file_name="IMG_OWN.jpg",
        process="铸件",
        sub_process="阀体",
        data=CLEAN_JPEG,
        summary="车间自拍的阀体",
        added_at=NOW,
    )
    assert asset.source_type == "self_shot"
    assert asset.license_status == "owned"
    assert asset.license_recorded is True

    text = Path(asset.description_path).read_text(encoding="utf-8")
    assert 'source_type: "self_shot"' in text
    assert 'license_status: "owned"' in text
    assert "metadata_stripped: true" in text

    entry = ingestor.registry.get(asset.asset_id)
    assert entry is not None
    assert entry["source_type"] == "self_shot"
    assert entry["license_status"] == "owned"
    assert entry["metadata_stripped"] is True


def test_external_source_without_authorization_is_rejected_before_touching_disk(tmp_path) -> None:
    """授权没写清楚的图，一个字节都不该落库（FR-5：先登记再入库）。"""
    ingestor = make_ingestor(tmp_path)
    with pytest.raises(LicenseDeclarationError, match="必须填写授权依据"):
        ingestor.add_image(
            file_name="customer.jpg",
            process="铸件",
            sub_process="阀体",
            data=CLEAN_JPEG,
            source_type="customer_provided",
            added_at=NOW,
        )
    assert not (tmp_path / "菲美得产品图片").exists()
    assert not (tmp_path / "RAG知识库" / "图片描述").exists()


def test_customer_provided_becomes_licensed_and_keeps_the_receipt(tmp_path) -> None:
    ingestor = make_ingestor(tmp_path)
    asset = ingestor.add_image(
        file_name="customer.jpg",
        process="铸件",
        sub_process="阀体",
        data=CLEAN_JPEG,
        source_type="customer_provided",
        authorization="客户 A 2026-09 邮件授权，仅限官网与领英",
        uploaded_by="张工",
        added_at=NOW,
    )
    assert asset.source_type == "customer_provided"
    assert asset.license_status == "licensed"

    text = Path(asset.description_path).read_text(encoding="utf-8")
    assert 'license_status: "licensed"' in text
    assert 'authorization: "客户 A 2026-09 邮件授权，仅限官网与领英"' in text
    assert 'uploaded_by: "张工"' in text

    catalog = load_catalog(tmp_path / "RAG知识库" / "图片描述", ingestor.registry)
    assert catalog[0].license_status == "licensed"
    assert catalog[0].license_recorded is True


def test_unknown_source_type_is_rejected(tmp_path) -> None:
    ingestor = make_ingestor(tmp_path)
    with pytest.raises(LicenseDeclarationError, match="未知的素材来源"):
        ingestor.add_image(
            file_name="x.jpg",
            process="铸件",
            sub_process="阀体",
            data=CLEAN_JPEG,
            source_type="picked_from_somewhere",
            added_at=NOW,
        )


def test_other_source_lands_as_pending(tmp_path) -> None:
    """来源说不清可以入库（留档），但许可状态是 pending——发不出去。"""
    ingestor = make_ingestor(tmp_path)
    asset = ingestor.add_image(
        file_name="misc.jpg",
        process="厂区_场景",
        sub_process="厂房",
        data=CLEAN_JPEG,
        source_type="other",
        authorization="来源不明，先存档待确认",
        added_at=NOW,
    )
    assert asset.license_status == "pending"


def test_metadata_is_stripped_before_the_file_hits_the_library(tmp_path) -> None:
    from pulse.services.media.tests.test_metadata import _jpeg_with_exif

    ingestor = make_ingestor(tmp_path)
    asset = ingestor.add_image(
        file_name="IMG_GPS.jpg",
        process="厂区_场景",
        sub_process="厂房",
        data=_jpeg_with_exif(orientation=6),
        added_at=NOW,
    )
    stored = Path(asset.source_path).read_bytes()
    assert b"PulseCam" not in stored
    assert b"SN123456" not in stored
    assert asset.metadata_stripped is True
    assert asset.shooting_time == "2026:09:11 06:30:00"

    text = Path(asset.description_path).read_text(encoding="utf-8")
    assert 'shooting_time: "2026:09:11 06:30:00"' in text


def test_editing_description_keeps_provenance(tmp_path) -> None:
    """编辑面板每次都是整份重写描述，溯源字段不能被洗掉。"""
    ingestor = make_ingestor(tmp_path)
    asset = ingestor.add_image(
        file_name="keep.jpg",
        process="铸件",
        sub_process="阀体",
        data=CLEAN_JPEG,
        source_type="licensed_stock",
        authorization="付费图库订单 #1234",
        uploaded_by="李工",
        added_at=NOW,
    )
    updated = ingestor.update_description(asset, summary="换了个摘要", details="换了细节说明")

    assert updated.license_status == "licensed"
    assert updated.authorization == "付费图库订单 #1234"
    text = Path(updated.description_path).read_text(encoding="utf-8")
    assert 'source_type: "licensed_stock"' in text
    assert 'authorization: "付费图库订单 #1234"' in text
    assert 'uploaded_by: "李工"' in text
    assert "换了个摘要" in text


def test_moving_asset_keeps_provenance(tmp_path) -> None:
    ingestor = make_ingestor(tmp_path)
    asset = ingestor.add_image(
        file_name="move.jpg",
        process="铸件",
        sub_process="阀体",
        data=CLEAN_JPEG,
        source_type="customer_provided",
        authorization="客户 B 微信确认，可用于产品页",
        added_at=NOW,
    )
    moved = ingestor.move_asset(asset, process="厂区_场景", sub_process="厂房")

    text = Path(moved.description_path).read_text(encoding="utf-8")
    assert 'license_status: "licensed"' in text
    assert 'authorization: "客户 B 微信确认，可用于产品页"' in text
    assert moved.license_status == "licensed"


def test_review_flags_are_stored_but_never_block_ingest(tmp_path) -> None:
    """画面复核标记只入库提示：有客户文件的图照样进得来，发不出去是发布前的事。"""
    ingestor = make_ingestor(tmp_path)
    asset = ingestor.add_image(
        file_name="bench.jpg",
        process="厂区_场景",
        sub_process="车间",
        data=CLEAN_JPEG,
        review_flags=("customer_doc", "safety_issue"),
        review_source="vision",
        added_at=NOW,
    )

    assert asset.review_flags == ("customer_doc", "safety_issue")
    assert asset.review_source == "vision"
    text = Path(asset.description_path).read_text(encoding="utf-8")
    assert 'review_flags: ["customer_doc", "safety_issue"]' in text
    assert 'review_source: "vision"' in text

    entry = ingestor.registry.get(asset.asset_id)
    assert entry["review_flags"] == ["customer_doc", "safety_issue"]

    catalog = load_catalog(tmp_path / "RAG知识库" / "图片描述", ingestor.registry)
    assert catalog[0].review_flags == ("customer_doc", "safety_issue")
    assert catalog[0].review_source == "vision"


def test_review_flags_survive_description_edit(tmp_path) -> None:
    ingestor = make_ingestor(tmp_path)
    asset = ingestor.add_image(
        file_name="worker.jpg",
        process="厂区_场景",
        sub_process="人员",
        data=CLEAN_JPEG,
        review_flags={"has_safety_issue": True},
        added_at=NOW,
    )
    updated = ingestor.update_description(asset, summary="换摘要", details="换细节")

    assert updated.review_flags == ("safety_issue",)
    assert updated.review_source == "manual"  # 没说是模型给的，按人工登记

    text = Path(updated.description_path).read_text(encoding="utf-8")
    assert 'review_flags: ["safety_issue"]' in text


# ---------- 换品类 / 删除 时，召回冷却台账必须跟着走 ----------


def _ledger_ingestor(tmp_path) -> tuple[MediaIngestor, RecallLedger]:
    rag_root = tmp_path / "RAG知识库" / "图片描述"
    media_root = tmp_path / "菲美得产品图片"
    ledger = RecallLedger(tmp_path / "ledger.sqlite3")
    ingestor = MediaIngestor(
        rag_root=rag_root,
        media_root=media_root,
        registry=MediaRegistry(rag_root / "_媒体登记表.json"),
        ledger=ledger,
    )
    return ingestor, ledger


def test_move_asset_rehomes_cooldown_records_to_the_new_id(tmp_path) -> None:
    """换品类会换 asset_id；冷却记录留在旧 id 上就成了查不到的孤儿。"""
    ingestor, ledger = _ledger_ingestor(tmp_path)
    asset = ingestor.add_image(
        file_name="IMG_MOVE.jpg",
        process="铸件",
        sub_process="阀体",
        data=JPEG,
        summary="阀体实拍",
        added_at=NOW,
    )
    assert ledger.mark_used(
        asset.asset_id, brand=ingestor.brand, content_id="c_1", used_at=NOW
    )

    moved = ingestor.move_asset(asset, process="加工件", sub_process="机床件")

    assert moved.asset_id != asset.asset_id
    assert ledger.usage_count(asset.asset_id, brand=ingestor.brand) == 0
    assert ledger.usage_count(moved.asset_id, brand=ingestor.brand) == 1
    assert ledger.last_used_at(moved.asset_id, brand=ingestor.brand) == NOW


def test_delete_asset_forgets_cooldown_records(tmp_path) -> None:
    ingestor, ledger = _ledger_ingestor(tmp_path)
    asset = ingestor.add_image(
        file_name="IMG_GONE.jpg",
        process="铸件",
        sub_process="阀体",
        data=JPEG,
        summary="阀体实拍",
        added_at=NOW,
    )
    ledger.mark_used(asset.asset_id, brand=ingestor.brand, used_at=NOW)

    ingestor.delete_asset(asset)

    assert ledger.usage_count(asset.asset_id, brand=ingestor.brand) == 0


def test_ingestor_without_ledger_still_moves_and_deletes(tmp_path) -> None:
    """台账是可选依赖：没接台账时换品类/删除不能因为 None 崩掉。"""
    ingestor = make_ingestor(tmp_path)
    asset = ingestor.add_image(
        file_name="IMG_NOLEDGER.jpg",
        process="铸件",
        sub_process="阀体",
        data=JPEG,
        summary="阀体实拍",
        added_at=NOW,
    )

    moved = ingestor.move_asset(asset, process="加工件", sub_process="机床件")
    assert moved.asset_id != asset.asset_id
    assert ingestor.delete_asset(moved).is_dir()


def test_video_uses_its_own_size_limit_instead_of_the_image_limit(
    tmp_path, monkeypatch
) -> None:
    """视频走 MAX_VIDEO_BYTES：超过图片上限但没超视频上限的视频必须能入库。"""
    import pulse.services.media.ingest as ingest_module

    monkeypatch.setattr(ingest_module, "MAX_VIDEO_BYTES", 8 * 1024)
    ingestor = make_ingestor(tmp_path, max_bytes=1024)
    video = b"\x00\x00\x00\x18ftypisom" + b"v" * (4 * 1024)

    asset = ingestor.add_media(
        file_name="pour.mp4",
        process="生产流程",
        sub_process="发泡",
        data=video,
        keywords=("浇注",),
        summary="浇注视频",
        added_at=NOW,
    )

    assert asset.is_video is True
    with pytest.raises(UnsupportedMediaError, match="超过上限"):
        ingestor.add_image(
            file_name="too_big.jpg",
            process="铸件",
            sub_process="阀体",
            data=JPEG + b"x" * 2048,
            added_at=NOW,
        )


def test_keywords_with_quotes_round_trip_through_front_matter(tmp_path) -> None:
    """关键词里出现英寸符号 1/2" 时，转义后必须能被解析回同一个值。"""
    from pulse.services.media.catalog import parse_front_matter

    ingestor = make_ingestor(tmp_path)
    asset = ingestor.add_image(
        file_name="valve_quote.jpg",
        process="铸件",
        sub_process="阀体",
        data=JPEG,
        keywords=('1/2" 螺纹', "grey iron"),
        summary="带英寸螺纹的阀体",
        added_at=NOW,
    )

    text = Path(asset.description_path).read_text(encoding="utf-8")
    header, _ = parse_front_matter(text)
    assert header["keywords"] == ['1/2" 螺纹', "grey iron"]
    assert asset.keywords == ('1/2" 螺纹', "grey iron")


def test_video_description_heading_is_not_image_wording(tmp_path) -> None:
    """视频描述标题不能写成"图片描述"，否则人工排查时会被误导。"""
    ingestor = make_ingestor(tmp_path)
    asset = ingestor.add_media(
        file_name="pour_2.mp4",
        process="生产流程",
        sub_process="发泡",
        data=b"\x00\x00\x00\x18ftypisom" + b"v" * 512,
        summary="浇注视频",
        added_at=NOW,
    )

    text = Path(asset.description_path).read_text(encoding="utf-8")
    assert "# pour_2.mp4 视频描述" in text


def test_metadata_note_is_kept_when_stripping_fails(tmp_path) -> None:
    """剥离失败/跳过时必须把原因写进描述与目录，而不是静默当成已剥离。"""
    ingestor = make_ingestor(tmp_path)
    asset = ingestor.add_media(
        file_name="broken.mp4",
        process="生产流程",
        sub_process="发泡",
        data=b"not-a-real-mp4",
        summary="坏视频",
        added_at=NOW,
    )

    assert asset.metadata_stripped is False
    assert asset.metadata_note
    catalog = load_catalog(tmp_path / "RAG知识库" / "图片描述", ingestor.registry)
    assert catalog[0].metadata_note == asset.metadata_note


# ---------- P3：索引计数与老素材溯源 ----------


def test_rebuild_index_counts_mkv_and_webm_as_videos(tmp_path) -> None:
    """`.mkv/.webm` 也是视频，不能按旧的 ".mp4/.mov/.avi" 白名单计成图片。"""
    ingestor = make_ingestor(tmp_path)
    folder = tmp_path / "RAG知识库" / "图片描述" / "生产流程" / "发泡"
    folder.mkdir(parents=True)
    for name in ("clip.mkv", "clip.webm"):
        (folder / f"{name}.md").write_text(
            "---\n"
            f'source_file: "{name}"\n'
            'process: "生产流程"\n'
            'sub_process: "发泡"\n'
            'content_type: "视频描述"\n'
            "---\n\n"
            f"# {name} 视频描述\n\n"
            "## 浇注画面\n",
            encoding="utf-8",
        )

    ingestor.rebuild_index(folder, process="生产流程", sub_process="发泡")

    text = (folder / "00_汇总索引.md").read_text(encoding="utf-8")
    assert "图片 0 张、视频 2 个" in text


def test_editing_legacy_asset_does_not_materialize_owned_license(tmp_path) -> None:
    """编辑没有 license_status 的老描述，不能把它洗成"自有素材已登记"。"""
    ingestor = make_ingestor(tmp_path)
    rag_root = tmp_path / "RAG知识库" / "图片描述"
    folder = rag_root / "加工件" / "机床件"
    folder.mkdir(parents=True)
    (folder / "IMG_OLD.md").write_text(
        "---\n"
        'source_file: "IMG_OLD.jpg"\n'
        'source_path: "D:/菲美得/菲美得产品图片/加工件/机床件/IMG_OLD.jpg"\n'
        'process: "加工件"\n'
        'sub_process: "机床件"\n'
        'content_type: "图片描述"\n'
        "---\n\n"
        "# IMG_OLD.jpg 图片描述\n\n"
        "## 老素材\n",
        encoding="utf-8",
    )
    legacy = load_catalog(rag_root, ingestor.registry)[0]
    assert legacy.license_recorded is False

    updated = ingestor.update_description(legacy, summary="改过的摘要")

    text = Path(updated.description_path).read_text(encoding="utf-8")
    assert "license_status" not in text
    assert "authorization" not in text
    assert "uploaded_by" not in text
    assert updated.license_recorded is False
    assert updated.license_status == legacy.license_status  # 内存里仍按老库默认值可发布
    assert load_catalog(rag_root, ingestor.registry)[0].license_recorded is False

