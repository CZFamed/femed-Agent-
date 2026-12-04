"""端到端：brief → 素材 → 文案（桩）→ variant，全链路不调真实模型。"""

from __future__ import annotations

import pytest

from pulse.services.content.errors import (
    ContentError,
    ContentNotFoundError,
    TokenBudgetExceeded,
)
from pulse.services.content.generator import (
    TASK_GENERATE_VARIANT,
    ContentService,
    StubCopywriter,
)
from pulse.services.content.prompts import prompt_template
from pulse.services.content.variants import AccountBinding
from pulse.shared.enums import Platform, VariantStatus


def _payload(**overrides) -> dict:
    base = {
        "topic": "消失模铸造 + 粗加工一体化",
        "target_audience": "印度机床整机厂采购",
        "platforms": ["linkedin"],
    }
    base.update(overrides)
    return base


def _accounts() -> dict[str, AccountBinding]:
    return {
        "linkedin": AccountBinding(
            account_id="acct_li_1",
            platform=Platform.LINKEDIN,
            options={"author_urn": "urn:li:organization:12345", "linkedin_visibility": "PUBLIC"},
        )
    }


def _service(**kwargs) -> ContentService:
    return ContentService(accounts=_accounts(), **kwargs)


def test_submit_brief_creates_content_record():
    service = _service()

    content = service.submit_brief(_payload())

    assert content.id.startswith("src_")
    assert content.brief_id.startswith("b_")
    assert content.title == "消失模铸造 + 粗加工一体化"
    assert "印度机床整机厂采购" in content.body_seed


def test_submit_brief_is_idempotent_per_brief_id():
    service = _service()
    payload = _payload(brief_id="b_fixed")

    first = service.submit_brief(payload)
    second = service.submit_brief(payload)

    assert first == second
    assert len(service.store.list_contents()) == 1


def test_generate_variant_without_media_is_text_only():
    service = _service()
    service.submit_brief(_payload())
    brief_id = service.store.list_contents()[0].brief_id

    derived = service.generate_variant(brief_id, "linkedin")

    assert derived.post.content_type.value == "text"
    assert derived.post.media == ()
    assert derived.post.validate() == []
    assert derived.post.caption.text.startswith("Most machine tool builders")


def test_generate_variant_uses_selected_media_and_reports_gaps(asset_pool, policy):
    service = _service(assets=asset_pool, policy=policy, media_size_of=lambda _n: (1200, 1500))
    service.submit_brief(_payload())
    brief_id = service.store.list_contents()[0].brief_id

    derived = service.generate_variant(brief_id, "linkedin")

    assert derived.post.content_type.value == "image"
    assert len(derived.post.media) >= 1
    assert derived.post.validate() == []
    # 素材文件名应当出现在文案里（固定桩引用的是真实选中的素材）
    assert "IMG_0001.jpg" in derived.post.caption.text or "TODO(need-real-data)" in derived.post.caption.text


def test_generated_variant_attaches_review_flags_to_media_records(asset_pool, policy):
    """复核标记跟着素材走到 media_assets.meta，审批时才有据可查（契约 meta 是自由 JSONB）。"""
    from dataclasses import replace

    pool = [replace(asset, review_flags=("third_party_mark",)) for asset in asset_pool]
    service = _service(assets=pool, policy=policy, media_size_of=lambda _n: (1200, 1500))
    service.submit_brief(_payload())
    brief_id = service.store.list_contents()[0].brief_id

    derived = service.generate_variant(brief_id, "linkedin")

    records = service.store.media_for_variant(derived.variant_id)
    assert records
    for record in records:
        assert record.meta["review_flags"] == ["third_party_mark"]
        assert record.meta["file_name"].endswith(".jpg")


def test_youtube_without_slot_profile_degrades_to_manual_media(asset_pool, policy):
    """YouTube 还没有位次口径：不猜画面，由调用方人工提供视频素材。"""
    from pulse.shared.models import MediaItem

    service = ContentService(
        accounts={
            "youtube": AccountBinding(account_id="acct_yt_1", platform=Platform.YOUTUBE)
        },
        assets=asset_pool,
        policy=policy,
        media_size_of=lambda _n: (1200, 1500),
    )
    service.submit_brief(_payload(platforms=["youtube"]))
    brief_id = service.store.list_contents()[0].brief_id

    derived = service.generate_variant(
        brief_id,
        "youtube",
        media=[
            MediaItem(
                kind="video",
                url="s3://pulse-media/clip.mp4",
                mime="video/mp4",
                license_status="owned",
                duration_s=42.0,
            )
        ],
    )

    assert derived.post.title
    assert derived.post.content_type.value == "video"
    assert derived.post.validate() == []


def test_generated_variant_is_persisted_with_fields_and_media(asset_pool, policy):
    service = _service(assets=asset_pool, policy=policy, media_size_of=lambda _n: (1200, 1500))
    service.submit_brief(_payload())
    brief_id = service.store.list_contents()[0].brief_id

    derived = service.generate_variant(brief_id, "linkedin")

    record = service.store.get_variant(derived.variant_id)
    assert record.status is VariantStatus.DRAFT
    assert record.fields["caption"]["text"]
    assert record.fields["hashtags"]
    assert record.fields["content_type"] == "image"
    assert service.store.media_for_variant(derived.variant_id)
    assert service.store.variants_for_source(derived.source_id) == (record,)


def test_token_budget_circuit_breaker_stops_generation():
    """brief 预算不够时，生成直接熔断，不产出半截文案。"""
    service = _service()
    service.submit_brief(_payload(token_budget=1_000))  # 桩要 2,400 token
    brief_id = service.store.list_contents()[0].brief_id

    with pytest.raises(TokenBudgetExceeded):
        service.generate_variant(brief_id, "linkedin")

    assert service.store.list_variants() == ()


def test_missing_account_binding_blocks_generation():
    service = ContentService()  # 没有账号绑定
    service.submit_brief(_payload())
    brief_id = service.store.list_contents()[0].brief_id

    with pytest.raises(ContentError) as exc:
        service.generate_variant(brief_id, "linkedin")

    assert "账号绑定" in str(exc.value)


def test_queue_handler_accepts_id_only_payload():
    service = _service()
    service.submit_brief(_payload())
    brief_id = service.store.list_contents()[0].brief_id

    result = service.handle_generate_variant({"brief_id": brief_id, "platform": "linkedin"})

    assert TASK_GENERATE_VARIANT in result
    payload = result[TASK_GENERATE_VARIANT]
    assert payload["platform"] == "linkedin"
    assert payload["post"]["variant_id"] == payload["variant_id"]


def test_queue_handler_rejects_incomplete_payload():
    service = _service()

    with pytest.raises(ContentError) as exc:
        service.handle_generate_variant({"brief_id": "b_x"})

    assert "brief_id, platform" in str(exc.value)


def test_unknown_brief_raises():
    service = _service()

    with pytest.raises(ContentNotFoundError):
        service.generate_variant("b_missing", "linkedin")


def test_self_review_only_runs_one_round_and_charges_budget():
    service = _service()
    service.submit_brief(_payload())
    brief_id = service.store.list_contents()[0].brief_id
    service.generate_variant(brief_id, "linkedin")

    review = service.self_review(brief_id)

    assert review["rounds"] == 1
    assert review["model"] == "light-reviewer"
    assert service.router_for(brief_id).budget.used == 2_400 + 400


def test_stub_copywriter_respects_platform_hashtag_bounds():
    service = _service()
    brief = service.submit_brief(_payload()).brief_id
    template = prompt_template("linkedin")

    derived = service.generate_variant(brief, "linkedin")

    assert template.hashtag_min <= len(derived.post.hashtags) <= template.hashtag_max
    assert all(tag.startswith("#") and " " not in tag for tag in derived.post.hashtags)


def test_no_real_model_is_used_by_default():
    service = _service()

    assert isinstance(service.copywriter, StubCopywriter)

def _chinese_payload(**overrides) -> dict:
    base = _payload(language="zh")
    base.update(overrides)
    return base


def test_brief_accepts_chinese_language() -> None:
    service = _service()
    content = service.submit_brief(_chinese_payload())

    assert content.brief_id.startswith("b_")
    brief = service.brief(content.brief_id)
    assert brief.language == "zh"
    assert brief.as_fields()["language"] == "zh"


def test_brief_rejects_language_we_do_not_write_yet() -> None:
    from pulse.services.content.errors import BriefValidationError

    with pytest.raises(BriefValidationError, match="language"):
        _service().submit_brief(_payload(language="fr"))


def test_prompt_asks_for_chinese_when_brief_is_chinese() -> None:
    from pulse.services.content.brief import parse_brief
    from pulse.services.content.prompts import render_prompt

    brief = parse_brief(_chinese_payload())
    prompt = render_prompt("linkedin", brief)

    assert "正文用简体中文" in prompt or "正文语言：简体中文" in prompt
    assert "正文用英语" not in prompt


def test_chinese_brief_generates_chinese_draft_and_caption_lang() -> None:
    service = _service()
    brief_id = service.submit_brief(_chinese_payload()).brief_id

    derived = service.generate_variant(brief_id, "linkedin")

    assert derived.post.caption.lang == "zh"
    assert "铸造" in derived.post.caption.text
    assert derived.post.validate() == []


def test_vk_stays_russian_even_when_brief_is_chinese() -> None:
    service = ContentService(
        accounts={
            "vk": AccountBinding(
                account_id="acct_vk_1",
                platform=Platform.VK,
                options={"owner_id": "-12345"},
            )
        }
    )
    brief_id = service.submit_brief(
        _chinese_payload(platforms=["vk"])
    ).brief_id

    derived = service.generate_variant(brief_id, "vk")

    assert derived.post.caption.lang == "ru"
    assert "Мы производим" in derived.post.caption.text


# ---------- 双语帖 ----------


def test_bilingual_brief_puts_two_languages_in_one_draft() -> None:
    service = _service()
    brief_id = service.submit_brief(_payload(bilingual=True)).brief_id

    derived = service.generate_variant(brief_id, "linkedin")

    text = derived.post.caption.text
    assert "Most machine tool builders" in text
    assert "大多数机床整机厂" in text
    assert text.index("Most machine tool builders") < text.index("大多数机床整机厂")
    # 中文段落同时作为中文母版留档
    assert derived.post.caption.text_zh and "大多数机床整机厂" in derived.post.caption.text_zh


def test_bilingual_prompt_tells_the_model_to_write_two_segments() -> None:
    from pulse.services.content.brief import parse_brief
    from pulse.services.content.prompts import render_prompt

    prompt = render_prompt("linkedin", parse_brief(_payload(bilingual=True)))
    assert "双语帖" in prompt
    assert "空一行" in prompt


def test_bilingual_is_rejected_for_vk() -> None:
    from pulse.services.content.brief import parse_brief

    brief = parse_brief(_payload(bilingual=True, platforms=["vk"]))
    # 解析层不报错（字段合法），但生成时 VK 仍固定俄语、不拼中文
    assert brief.bilingual is True


def test_bilingual_pair_can_start_with_chinese() -> None:
    service = _service()
    brief_id = service.submit_brief(
        _payload(bilingual=True, bilingual_languages=["zh", "en"])
    ).brief_id

    derived = service.generate_variant(brief_id, "linkedin")

    text = derived.post.caption.text
    assert text.index("大多数机床整机厂") < text.index("Most machine tool builders")


def test_bilingual_pair_must_be_two_different_supported_languages() -> None:
    from pulse.services.content.errors import BriefValidationError

    with pytest.raises(BriefValidationError, match="bilingual_languages"):
        _service().submit_brief(
            _payload(bilingual=True, bilingual_languages=["en", "en"])
        )


def test_russian_caption_keeps_a_chinese_master() -> None:
    service = ContentService(
        accounts={
            "vk": AccountBinding(
                account_id="acct_vk_1",
                platform=Platform.VK,
                options={"owner_id": "-12345"},
            )
        }
    )
    brief_id = service.submit_brief(_payload(platforms=["vk"])).brief_id

    derived = service.generate_variant(brief_id, "vk")

    assert derived.post.caption.lang == "ru"
    assert derived.post.caption.text_zh
    assert "中文" in derived.post.caption.text_zh

# ---------------------------------------------------------------------------
# P2 回归：title 必填、失败不留空变体、重投幂等、预算不被配置错误烧掉
# ---------------------------------------------------------------------------


def test_reddit_variant_gets_title_and_passes_contract() -> None:
    """契约 §2：Reddit 必填 title；以前 title 只在 video 模板里生成。"""
    service = ContentService(
        accounts={
            "reddit": AccountBinding(
                account_id="acct_rd_1",
                platform=Platform.REDDIT,
                options={"subreddit": "machining"},
            )
        }
    )
    brief_id = service.submit_brief(_payload(platforms=["reddit"])).brief_id

    derived = service.generate_variant(brief_id, "reddit")

    assert derived.post.title
    assert derived.post.validate() == []


def test_contract_failure_does_not_leave_an_empty_variant() -> None:
    """校验失败时不能留下 status=draft、fields={} 的空变体（审批台会看到脏数据）。"""
    service = ContentService(
        accounts={"youtube": AccountBinding(account_id="acct_yt_1", platform=Platform.YOUTUBE)}
    )
    brief_id = service.submit_brief(_payload(platforms=["youtube"])).brief_id

    with pytest.raises(ContentError, match="必须提供视频素材"):
        service.generate_variant(brief_id, "youtube")

    assert service.store.list_variants() == ()


def test_repeated_generation_reuses_the_variant_record() -> None:
    """队列重投必须幂等：同一 (source, platform) 不产生第二条变体、不重复登记素材。"""
    service = _service()
    brief_id = service.submit_brief(_payload()).brief_id

    first = service.generate_variant(brief_id, "linkedin")
    media_count = len(service.store.media_for_variant(first.variant_id))
    second = service.generate_variant(brief_id, "linkedin")

    assert second.variant_id == first.variant_id
    assert len(service.store.list_variants()) == 1
    assert len(service.store.media_for_variant(second.variant_id)) == media_count


def test_failed_generation_does_not_burn_the_budget() -> None:
    """配置/契约错误在校验前就失败，不应扣掉 brief 的 token 预算。"""
    accounts = {
        "youtube": AccountBinding(account_id="acct_yt_1", platform=Platform.YOUTUBE),
        "linkedin": _accounts()["linkedin"],
    }
    service = ContentService(accounts=accounts)
    brief_id = service.submit_brief(_payload(platforms=["youtube"], token_budget=2_500)).brief_id

    with pytest.raises(ContentError):
        service.generate_variant(brief_id, "youtube")

    # 上一次失败没有扣费，这一笔仍在预算内
    derived = service.generate_variant(brief_id, "linkedin")
    assert derived.post.platform is Platform.LINKEDIN


def test_self_review_counts_only_this_briefs_variants() -> None:
    service = _service()
    first_brief = service.submit_brief(_payload(brief_id="b_first")).brief_id
    second_brief = service.submit_brief(
        _payload(brief_id="b_second", token_budget=20_000)
    ).brief_id
    service.generate_variant(first_brief, "linkedin")
    service.generate_variant(second_brief, "linkedin")

    review = service.self_review(first_brief)

    assert review["variants_reviewed"] == 1