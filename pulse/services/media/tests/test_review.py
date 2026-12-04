"""复核标记与发布前审核台账（第 3、4 步）。

这里守的三条纪律：

* 复核标记是**提示**——他人商标只提醒，不该挡住入库；
* 涉密与防护缺失**要拦**——客户文件不可豁免，防护缺失可由管理员写明理由放行；
* 发布前的判定要**留痕**——被拦下的发布同样写一行台账，事后被问能解释清楚。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

import pytest

from pulse.services.media.review import (
    REVIEW_CUSTOMER_DOC,
    REVIEW_SAFETY,
    REVIEW_THIRD_PARTY_MARK,
    GateDecision,
    MediaReviewEntry,
    PublishAuditLedger,
    PublishReviewGate,
    ReviewFlags,
    assess_publish,
    classify,
    entries_from_records,
    normalize_keys,
    parse_flag,
)

NOW = datetime(2026, 11, 26, 9, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------- 标记解析


@pytest.mark.parametrize(
    "value,expected",
    [
        (True, True),
        (False, False),
        (1, True),
        (0, False),
        ("true", True),
        ("TRUE", True),
        ("yes", True),
        ("是", True),
        ("有", True),
        ("false", False),
        ("不确定", False),
        (None, False),
    ],
)
def test_parse_flag_tolerates_model_and_form_spellings(value: object, expected: bool) -> None:
    assert parse_flag(value) is expected


def test_normalize_keys_accepts_model_fields_and_keeps_display_order() -> None:
    # 模型返回的是 has_xxx 口径；入库后统一成 customer_doc / safety_issue / third_party_mark
    keys = normalize_keys({"has_safety_issue": "true", "has_customer_doc": True, "has_other": True})
    assert keys == (REVIEW_CUSTOMER_DOC, REVIEW_SAFETY)


def test_normalize_keys_drops_unknown_flags() -> None:
    assert normalize_keys(["safety_issue", "has_logo", "bogus"]) == (REVIEW_SAFETY,)


def test_legacy_face_flag_is_ignored() -> None:
    # 2026-11-26 起不再判人脸（肖像权由拍摄人员当场保证），老数据里的 face 读入即丢弃
    assert normalize_keys(["face"]) == ()
    assert ReviewFlags.from_header({"review_flags": ["face"]}).keys == ()


def test_classify_splits_blocking_from_warnings() -> None:
    blocking, warnings = classify(
        [REVIEW_THIRD_PARTY_MARK, REVIEW_SAFETY, REVIEW_CUSTOMER_DOC]
    )
    assert blocking == (REVIEW_CUSTOMER_DOC, REVIEW_SAFETY)
    assert warnings == (REVIEW_THIRD_PARTY_MARK,)


def test_review_flags_object_round_trips_through_header() -> None:
    flags = ReviewFlags.from_mapping({"has_safety_issue": True, "has_customer_doc": True})
    assert flags.keys == (REVIEW_CUSTOMER_DOC, REVIEW_SAFETY)
    assert flags.blocking_keys == (REVIEW_CUSTOMER_DOC, REVIEW_SAFETY)
    assert flags.warning_keys == ()
    assert flags.labels == ("画面中有客户文件", "画面中有防护缺失")
    assert ReviewFlags.from_header({"review_flags": flags.to_header()}) == flags
    assert ReviewFlags.from_header({}) == ReviewFlags()
    assert ReviewFlags().to_header() == []


# ---------------------------------------------------------------- 发布前判定


def test_pending_license_blocks_publish() -> None:
    decision = assess_publish([MediaReviewEntry(file_name="a.jpg", license_status="pending")])
    assert decision.allowed is False
    assert decision.decision == "block"
    assert decision.blocking[0].rule == "copyright.license_pending"
    assert "FR-5" in decision.blocking[0].message


def test_empty_license_is_treated_as_unrecorded_and_blocks() -> None:
    decision = assess_publish([MediaReviewEntry(file_name="a.jpg", license_status="")])
    assert decision.allowed is False
    assert "未登记" in decision.summary()


def test_entry_defaults_to_unrecorded_and_blocks() -> None:
    """回归：``license_status`` 曾经默认 "owned"，等于"漏填许可就当自有素材"。

    默认值必须是空串，交给 ``assess_publish`` 按"未登记"拦下（FR-5）。
    """
    entry = MediaReviewEntry(file_name="unknown.jpg")
    assert entry.license_status == ""
    decision = assess_publish([entry])
    assert decision.allowed is False
    assert decision.blocking[0].rule == "copyright.license_pending"


def test_customer_document_blocks_publish_and_cannot_be_overridden() -> None:
    decision = assess_publish(
        [MediaReviewEntry(file_name="bench.jpg", license_status="owned", review_flags=(REVIEW_CUSTOMER_DOC,))]
    )
    assert decision.allowed is False
    assert decision.blocking[0].rule == "copyright.customer_document"
    assert decision.blocking[0].waivable is False
    assert "涉密" in decision.blocking[0].message
    assert decision.overridable is False


def test_safety_issue_blocks_publish_but_can_be_overridden() -> None:
    decision = assess_publish(
        [MediaReviewEntry(file_name="grinder.jpg", license_status="owned", review_flags=(REVIEW_SAFETY,))]
    )
    assert decision.allowed is False
    assert decision.decision == "block"
    assert decision.blocking[0].rule == "safety.missing_protection"
    assert decision.blocking[0].waivable is True
    assert decision.overridable is True
    assert decision.must_review is True


def test_third_party_mark_only_warns_and_does_not_force_review() -> None:
    decision = assess_publish(
        [MediaReviewEntry(file_name="plate.jpg", license_status="owned", review_flags=(REVIEW_THIRD_PARTY_MARK,))]
    )
    assert decision.allowed is True
    assert decision.decision == "warn"
    assert decision.must_review is False
    assert [finding.rule for finding in decision.warnings] == ["copyright.third_party_mark"]
    assert "可放行" in decision.summary()


def test_clean_asset_passes_without_review() -> None:
    decision = assess_publish([MediaReviewEntry(file_name="ok.jpg", license_status="owned")])
    assert decision.allowed is True
    assert decision.decision == "pass"
    assert decision.must_review is False
    assert decision.summary() == "发布前审核通过"


# ---------------------------------------------------------------- 台账


@dataclass
class _FakeMediaRecord:
    """与 `MediaAssetRecord` 同形的记录（内容域不 import 素材域，这里按属性读）。"""

    id: str
    oss_key: str
    license_status: str
    meta: dict


def test_entries_from_records_reads_meta_and_falls_back_to_oss_key() -> None:
    records = [
        _FakeMediaRecord(
            id="v1_m1",
            oss_key="s3://pulse-media/a.jpg",
            license_status="licensed",
            meta={
                "file_name": "a.jpg",
                "review_flags": ["third_party_mark"],
                "review_source": "vision",
            },
        ),
        _FakeMediaRecord(
            id="v1_m2", oss_key="s3://pulse-media/b.jpg", license_status="owned", meta={}
        ),
    ]
    entries = entries_from_records(records)
    assert entries[0].file_name == "a.jpg"
    assert entries[0].review_flags == (REVIEW_THIRD_PARTY_MARK,)
    assert entries[0].review_source == "vision"
    assert entries[1].file_name == "b.jpg"  # 没有 meta 时用 oss_key 末段
    assert entries[1].asset_id == "v1_m2"


def test_ledger_records_every_asset_and_can_be_filtered(tmp_path) -> None:
    ledger = PublishAuditLedger(tmp_path / "publish_review.sqlite3")
    decision = assess_publish(
        [
            MediaReviewEntry(file_name="a.jpg", license_status="owned"),
            MediaReviewEntry(
                file_name="b.jpg", license_status="licensed", review_flags=(REVIEW_CUSTOMER_DOC,)
            ),
        ],
        checked_at=NOW.isoformat(),
    )
    rows = ledger.record_decision(
        decision, variant_id="var_1", actor="张三", note="发布前复核", decided_at=NOW
    )
    assert rows == 2
    assert ledger.count() == 2
    # 一次审核一条结论，整批按同一个 decision 落账
    assert ledger.count(decision="block") == 2
    history = ledger.history(variant_id="var_1")
    assert [row["file_name"] for row in history] == ["b.jpg", "a.jpg"]  # 倒序
    assert history[0]["review_flags"] == [REVIEW_CUSTOMER_DOC]
    assert history[0]["actor"] == "张三"


def test_gate_persists_decisions_but_peek_does_not(tmp_path) -> None:
    ledger = PublishAuditLedger(tmp_path / "publish_review.sqlite3")
    gate = PublishReviewGate(ledger)
    records = [
        _FakeMediaRecord(
            id="v1_m1",
            oss_key="s3://pulse-media/plan.jpg",
            license_status="owned",
            meta={"file_name": "plan.jpg", "review_flags": ["customer_doc"]},
        )
    ]
    peeked = gate.peek("var_1", records)
    assert peeked.allowed is False
    assert ledger.count() == 0  # 只看不记账（翻页不该留痕）

    checked = gate.check("var_1", records, actor="李四")
    assert checked.allowed is False
    assert ledger.count() == 1
    row = ledger.history(variant_id="var_1")[0]
    assert row["decision"] == "block"
    assert row["actor"] == "李四"


def test_gate_lets_admin_override_missing_protection_with_a_reason(tmp_path) -> None:
    ledger = PublishAuditLedger(tmp_path / "publish_review.sqlite3")
    gate = PublishReviewGate(ledger)
    records = [
        _FakeMediaRecord(
            id="v1_m1",
            oss_key="s3://pulse-media/grinder.jpg",
            license_status="owned",
            meta={"file_name": "grinder.jpg", "review_flags": ["safety_issue"]},
        )
    ]
    blocked = gate.check("var_1", records, actor="王五")
    assert blocked.allowed is False

    allowed = gate.check(
        "var_1",
        records,
        actor="王五",
        allow_override=True,
        override_note="护罩已停用，补拍来不及，客户已同意",
    )
    assert allowed.allowed is True
    assert allowed.overridden is True
    assert allowed.decision == "override"
    assert "已由管理员豁免" in allowed.summary()
    row = ledger.history(variant_id="var_1")[0]
    assert row["decision"] == "override"
    assert "护罩已停用" in row["note"]
    assert "原判定" in row["note"]


def test_gate_refuses_to_override_customer_documents(tmp_path) -> None:
    ledger = PublishAuditLedger(tmp_path / "publish_review.sqlite3")
    gate = PublishReviewGate(ledger)
    records = [
        _FakeMediaRecord(
            id="v1_m1",
            oss_key="s3://pulse-media/order.jpg",
            license_status="owned",
            meta={"file_name": "order.jpg", "review_flags": ["customer_doc"]},
        )
    ]
    decision = gate.check(
        "var_1", records, actor="管理员", allow_override=True, override_note="客户同意"
    )
    assert decision.allowed is False
    assert decision.overridden is False
    assert ledger.history(variant_id="var_1")[0]["decision"] == "block"


def test_gate_without_ledger_still_decides() -> None:
    gate = PublishReviewGate(None)
    decision = gate.check("var_1", [])
    assert isinstance(decision, GateDecision)
    assert decision.allowed is True
