"""按平台生成短文（所有者：root）。

依据：《菲美得_四平台推荐风格与方式报告_v1.md》(2026-09-11 第 2 版)
§2.1 文案结构 / §2.2 平台机制 / §3 逐平台风格规范 / §8.3 禁用语。

报告的核心结论是"四个平台不是四种排版，是四种说服顺序"——同一条素材，
LinkedIn 要按"钩子→痛点→能力证据→产品→CTA→标签"写 600–1,200 字符，
TikTok 只要"钩子→一句结论→标签"且不超过 150 字符。本模块把那些约束
固化成 ``CaptionSpec``，让模型在规格内写，再**逐条校验**并把结果回显给用户。

铁律（AGENTS.md §3.7 不伪造数据）：模型只能使用给定素材描述里的可见事实。
材质牌号、公差、单重、月产能、检测结果、认证、客户名称一律不得编造；
模型若输出了这类表述，会被 ``find_unverified_claims`` 与禁用语表标出。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from pulse.services.media.describe import (
    SYSTEM_PROMPT,
    OutputTruncatedError,
    VisionConfig,
    _loads_json_object,
    check_response_complete,
    escalated_budget,
    find_unverified_claims,
    post_json,
)
from pulse.services.media.platforms import PlatformProfile, platform_profile

#: 报告 §8.3 禁用语：无法证实或构成承诺的表述
BANNED_PHRASES: tuple[str, ...] = (
    "world-class",
    "world class",
    # 报告 §8.3 明令禁止裸 "leading"（不止 "leading manufacturer"）；
    # 只做提示/告警，不拦发布。
    "leading",
    "no.1",
    "no. 1",
    "best price",
    "zero risk",
    "零封号",
    "保证通过",
    "保证交期",
    "guaranteed",
)

_URL_PATTERN = re.compile(r"https?://|www\.", re.IGNORECASE)

#: 短文比"描述"长得多（LinkedIn 600–1,200 字符、VK 500–1,500 字符且要双语），
#: 且模型会先"思考"吃掉大量输出预算，沿用描述那档 2,000 token 会被截断。
CAPTION_MAX_TOKENS = 8000

#: 写短文不需要深度推理。实测 thinking 段会把 4,000 token 预算整个吃光、
#: 正文一个字都出不来；降到 low 后思考收敛到 1,000–3,000 token 且正常产出。
CAPTION_REASONING_EFFORT = "low"

#: 短文正文可选的语言（key → 界面显示名）。
#: 默认跟随平台规格（``CaptionSpec.language``）：LinkedIn/Facebook/TikTok 英语、VK 俄语。
CAPTION_LANGUAGES: dict[str, str] = {
    "en": "英语",
    "zh": "中文",
    "ru": "俄语",
}

_CYRILLIC_PATTERN = re.compile(r"[\u0400-\u04FF]")
_CJK_PATTERN = re.compile(r"[\u4e00-\u9fff]")
_LATIN_PATTERN = re.compile(r"[A-Za-z]")
_EMOJI_PATTERN = re.compile(
    "[" 
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0001F1E6-\U0001F1FF"
    "]"
)


def _segment_matches(language: str, segment: str) -> bool:
    """粗判一段文字是否像目标语言（只看字形，不做语义判断）。

    双语帖子要按语言拆分/核对段序，不能依赖"含拉丁字母"这种条件：
    俄语段里一个拉丁字母都没有，中文段也没有。
    """
    if language == "ru":
        return bool(_CYRILLIC_PATTERN.search(segment))
    if language == "zh":
        return bool(_CJK_PATTERN.search(segment))
    if language == "en":
        return bool(_LATIN_PATTERN.search(segment))
    return False


@dataclass(frozen=True)
class CaptionSpec:
    """一个平台的短文规格（直接对应报告里的风格规范表）。"""

    key: str
    name: str
    language: str
    min_chars: int
    max_chars: int
    hashtag_min: int
    hashtag_max: int
    emoji_max: int
    fold_chars: int
    structure: tuple[str, ...]
    link_rule: str
    style_rules: tuple[str, ...] = field(default=())
    needs_first_comment: bool = False
    #: 该平台是否允许把链接放进正文（LinkedIn / Facebook 正文带链接会显著降权）
    link_in_body_allowed: bool = False

    @property
    def structure_text(self) -> str:
        return " → ".join(self.structure)

    @property
    def length_text(self) -> str:
        return f"{self.min_chars}–{self.max_chars} 字符"

    def as_payload(self) -> dict[str, object]:
        return {
            "key": self.key,
            "name": self.name,
            "language": self.language,
            "min_chars": self.min_chars,
            "max_chars": self.max_chars,
            "hashtag_min": self.hashtag_min,
            "hashtag_max": self.hashtag_max,
            "emoji_max": self.emoji_max,
            "fold_chars": self.fold_chars,
            "structure": list(self.structure),
            "structure_text": self.structure_text,
            "length_text": self.length_text,
            "link_rule": self.link_rule,
            "link_in_body_allowed": self.link_in_body_allowed,
        }


#: 四个平台的短文规格（报告 §2.1 + §3）
CAPTION_SPECS: dict[str, CaptionSpec] = {
    "linkedin": CaptionSpec(
        key="linkedin",
        name="LinkedIn",
        language="en",
        min_chars=600,
        max_chars=1200,
        hashtag_min=3,
        hashtag_max=5,
        emoji_max=2,
        fold_chars=210,
        structure=("钩子行", "痛点", "能力证据（分点）", "产品范围", "CTA", "标签"),
        link_rule="正文不放链接，链接放第一条评论",
        needs_first_comment=True,
        style_rules=(
            "第一行必须是对方的利益或痛点，绝不是自我介绍",
            "能力证据要分点写（CASTING / MACHINING / VERIFICATION / FINISHING），采购是扫读的",
            "每段 1–2 行，段间空行，不要写成一整块",
            "工程语言、克制、可信；emoji 最多 2 个且只做功能型分隔",
            "结尾用提问收尾，带起评论",
        ),
    ),
    "facebook": CaptionSpec(
        key="facebook",
        name="Facebook",
        language="en",
        min_chars=150,
        max_chars=400,
        hashtag_min=1,
        hashtag_max=2,
        emoji_max=4,
        fold_chars=120,
        structure=("场景描述", "一句结论", "提问收尾", "标签"),
        link_rule="正文不放链接，链接放评论",
        needs_first_comment=True,
        style_rules=(
            "比 LinkedIn 更口语、更有画面感，但仍克制",
            "场景描述控制在 3 段以内，前 2 行决定是否被展开",
            "可以用 2–4 个 emoji，允许一个画面型（🏭 🔥）",
            "标签只 1–2 个，过多降权",
        ),
    ),
    "tiktok": CaptionSpec(
        key="tiktok",
        name="TikTok",
        language="en",
        min_chars=60,
        max_chars=150,
        hashtag_min=4,
        hashtag_max=5,
        emoji_max=3,
        fold_chars=60,
        structure=("钩子（首行）", "一句结论", "标签"),
        link_rule="正文与评论都不放链接，链接只放主页简介",
        style_rules=(
            "首行即钩子，画面优先于文字",
            "不谈采购、不谈产能，不写「本公司专业生产…」式开场",
            "1–3 个 emoji，服务于情绪",
            "标签 4–5 个品类词",
        ),
    ),
    "vk": CaptionSpec(
        key="vk",
        name="VK",
        language="ru",
        min_chars=500,
        max_chars=1500,
        hashtag_min=2,
        hashtag_max=5,
        emoji_max=2,
        fold_chars=200,
        structure=("企业介绍", "工艺", "产品", "设备", "合作方式"),
        link_rule="外链可以直接放正文（VK 外链降权较轻）",
        link_in_body_allowed=True,
        style_rules=(
            "对外文案用俄语；中文只作内部母版，不要贴进帖子",
            "语气比 LinkedIn 更正式、更完整，可用企业介绍式叙述",
            "标签 2–5 个，可含西里尔字母",
            "前 2–3 行决定是否被展开",
        ),
    ),
}


def caption_spec(key: str | None) -> CaptionSpec | None:
    return CAPTION_SPECS.get((key or "").strip().lower())


@dataclass(frozen=True)
class CaptionCheck:
    """一条校验结果，回显到界面上让用户自己判断。"""

    name: str
    ok: bool
    detail: str = ""

    def as_payload(self) -> dict[str, object]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}


@dataclass(frozen=True)
class CaptionResult:
    platform: str
    language: str
    text: str
    hashtags: tuple[str, ...]
    first_comment: str = ""
    text_zh: str = ""
    #: 双语短文里第二语言的完整正文（仅在 ``bilingual`` 时非空）
    text_alt: str = ""
    #: 第二语言（``text_alt`` 的语言 key）
    alt_language: str = ""
    checks: tuple[CaptionCheck, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def full_text(self) -> str:
        """正文 + 标签，可直接复制发布。"""
        tags = " ".join(self.hashtags)
        return f"{self.text}\n\n{tags}".strip() if tags else self.text

    def as_payload(self) -> dict[str, object]:
        return {
            "platform": self.platform,
            "language": self.language,
            "text": self.text,
            "text_zh": self.text_zh,
            "text_alt": self.text_alt,
            "alt_language": self.alt_language,
            "bilingual": bool(self.text_alt),
            "hashtags": list(self.hashtags),
            "first_comment": self.first_comment,
            "full_text": self.full_text,
            "char_count": len(self.text),
            "checks": [item.as_payload() for item in self.checks],
            "warnings": list(self.warnings),
        }


def count_emoji(text: str) -> int:
    return len(_EMOJI_PATTERN.findall(text or ""))


def validate_caption(
    spec: CaptionSpec,
    text: str,
    hashtags: Iterable[str],
    text_zh: str = "",
    *,
    language: str | None = None,
    languages: tuple[str, ...] = (),
    segment_lengths: tuple[str, ...] = (),
) -> tuple[tuple[CaptionCheck, ...], tuple[str, ...]]:
    """按规格逐条校验，返回 ``(校验结果, 警告)``。

    ``language`` 是**本次实际生成正文的语言**（默认跟随平台规格）。
    它只影响语言类校验（俄语看西里尔字母、中文看汉字）与"中文母版"提示。

    ``languages`` 用于双语短文：逐个语言检查正文里是否真的有那段文字
    （英语看拉丁字母、中文看汉字、俄语看西里尔字母）。

    ``text_zh`` 是中文母版：母版缺失不拦发布，但会提示补一份——
    没有中文对照，俄语/英语正文对不对、能不能复用到别的市场，没人能复核。

    ``segment_lengths`` 用于双语短文：平台的字数上限是**按每段**算的，
    传进来就逐段校验，而不是拿两段合并后的总长度去卡。
    """
    lang = language or spec.language
    tags = [str(tag).strip() for tag in hashtags if str(tag).strip()]
    body = text or ""
    checks: list[CaptionCheck] = []
    warnings: list[str] = []

    length = len(body)
    segments = [part for part in (segment_lengths or ()) if part]
    if len(segments) > 1:
        segment_sizes = [len(part) for part in segments]
        out_of_range = [
            index
            for index, size in enumerate(segment_sizes)
            if not spec.min_chars <= size <= spec.max_chars
        ]
        detail = "；".join(
            f"第 {index + 1} 段 {size} 字符" for index, size in enumerate(segment_sizes)
        ) + f"（每段要求 {spec.length_text}）"
        checks.append(
            CaptionCheck(
                "长度",
                not out_of_range,
                detail
                + (
                    ""
                    if not out_of_range
                    else "，偏短" if any(segment_sizes[i] < spec.min_chars for i in out_of_range)
                    else "，偏长"
                ),
            )
        )
    else:
        in_range = spec.min_chars <= length <= spec.max_chars
        checks.append(
            CaptionCheck(
                "长度",
                in_range,
                f"{length} 字符（要求 {spec.length_text}）"
                + ("" if in_range else ("，偏短" if length < spec.min_chars else "，偏长")),
            )
        )

    tag_ok = spec.hashtag_min <= len(tags) <= spec.hashtag_max
    checks.append(
        CaptionCheck(
            "标签数",
            tag_ok,
            f"{len(tags)} 个（要求 {spec.hashtag_min}–{spec.hashtag_max} 个）",
        )
    )

    malformed = [tag for tag in tags if not tag.startswith("#") or " " in tag]
    checks.append(
        CaptionCheck("标签规范", not malformed, "违规：" + "、".join(malformed) if malformed else "均以 # 开头且无空格")
    )

    emoji_count = count_emoji(body)
    checks.append(
        CaptionCheck("emoji", emoji_count <= spec.emoji_max, f"{emoji_count} 个（上限 {spec.emoji_max}）")
    )

    lowered = body.lower()
    banned = [word for word in BANNED_PHRASES if word in lowered]
    if banned:
        warnings.append("命中禁用语：" + "、".join(banned) + "（报告 §8.3）")
    checks.append(CaptionCheck("禁用语", not banned, "、".join(banned) if banned else "未命中"))

    claims = find_unverified_claims(body)
    if claims:
        warnings.append(
            "出现数字/规格类表述（" + "、".join(claims) + "）：确属可公开的真实数据才可保留"
        )
    checks.append(
        CaptionCheck("未核实参数", not claims, "、".join(claims) if claims else "未发现")
    )

    has_url = bool(_URL_PATTERN.search(body))
    if not spec.link_in_body_allowed and has_url:
        checks.append(CaptionCheck("外链位置", False, "正文出现链接，应移到评论或主页简介"))
    elif spec.link_in_body_allowed and has_url:
        checks.append(CaptionCheck("外链位置", True, spec.link_rule))
    else:
        checks.append(CaptionCheck("外链位置", True, "正文无链接；" + spec.link_rule))

    for item in (languages or (lang,)):
        if item == "ru":
            has_ru = bool(_CYRILLIC_PATTERN.search(body))
            checks.append(
                CaptionCheck("俄语", has_ru, "含西里尔字母" if has_ru else "未见西里尔字母，可能不是俄语")
            )
        elif item == "zh":
            has_zh = bool(_CJK_PATTERN.search(body))
            checks.append(
                CaptionCheck("中文", has_zh, "含汉字" if has_zh else "未见汉字，可能不是中文")
            )
        elif item == "en":
            has_en = bool(_LATIN_PATTERN.search(body))
            checks.append(
                CaptionCheck("英语", has_en, "含拉丁字母" if has_en else "未见拉丁字母，可能不是英语")
            )

    fold_preview = body[: spec.fold_chars].strip()
    checks.append(
        CaptionCheck("折叠区", bool(fold_preview), f"前 {spec.fold_chars} 字符内是否有钩子：" + fold_preview[:60])
    )

    master = (text_zh or "").strip()
    language_set = set(languages or (lang,))
    if lang == "zh":
        # 正文本身就是中文，不需要再附一份中文母版
        checks.append(CaptionCheck("中文母版", True, "正文即中文，无需另附母版"))
    elif languages and "zh" in language_set:
        # 双语里已经有一段中文，母版就是那段，不必再单独要一份
        checks.append(CaptionCheck("中文母版", True, "双语含中文段，母版即正文中的中文"))
    elif languages and "zh" not in language_set:
        # 英文 + 俄语之类不含中文的组合：正文里没有中文，但仍要一份中文母版供审校
        if not master:
            warnings.append(
                "没有中文母版：建议补一份中文对照（审校、复用到别的语言市场都靠它）。"
            )
        checks.append(
            CaptionCheck(
                "中文母版",
                bool(master),
                f"{len(master)} 字符" if master else "缺失，建议补一份中文对照",
            )
        )
    else:
        if not master:
            warnings.append(
                "没有中文母版：建议补一份中文对照（审校、复用到别的语言市场都靠它）。"
            )
        checks.append(
            CaptionCheck(
                "中文母版",
                bool(master),
                f"{len(master)} 字符" if master else "缺失，建议补一份中文对照",
            )
        )
    return tuple(checks), tuple(warnings)


def build_caption_instructions(
    spec: CaptionSpec,
    profile: PlatformProfile | None = None,
    *,
    language: str | None = None,
    bilingual: tuple[str, str] | None = None,
) -> str:
    """按报告拼出系统提示词。

    ``language`` 是本次要生成的正文语言（默认跟随 ``spec.language``）：
    英语 → 另附中文母版供审校；中文 → 正文即母版，不再另附；
    俄语 → 另附中文母版（VK 的既有做法）。

    ``bilingual`` 是双语短文的 ``(第一段语言, 第二段语言)``：同一帖里先写第一段、
    空一行再写第二段，两段各自完整可读；此时不再单独要 ``text_zh`` 母版。
    """
    lines = [
        "你是沧州菲美得（工业铸件与粗加工一体化，河北沧州）的海外社媒文案。",
        f"现在要写出 **{spec.name}** 平台的帖子短文，严格遵循下面的模式。",
        "",
        "【只能使用给定素材描述里的可见事实】"
        "严禁编造材质牌号、公差、单重、月产能、检测结果、认证、客户名称、出口国家。"
        "看不见或没给的信息就不要写，改用不涉及数字的表述。",
        "严禁使用无法证实的形容（world-class / leading / No.1 / best price 等）"
        "与任何承诺性表述（零封号 / 保证交期 等）。",
        "",
        f"【结构】{spec.structure_text}",
        f"【长度】正文 {spec.length_text}",
        f"【标签】{spec.hashtag_min}–{spec.hashtag_max} 个，已含 #，不含空格",
        f"【emoji】最多 {spec.emoji_max} 个",
        f"【折叠位置】前 {spec.fold_chars} 字符决定读者是否展开，钩子必须落在这里",
        f"【外链】{spec.link_rule}",
    ]
    fields: list[str] = ["text（正文）", "hashtags（标签数组）"]
    if bilingual is not None:
        first, second = bilingual
        first_label = CAPTION_LANGUAGES.get(first, first)
        second_label = CAPTION_LANGUAGES.get(second, second)
        lines.append(
            f"【语言】双语帖：正文分两段，第一段用{first_label}，空一行后第二段用{second_label}。"
            "两段各自完整可读、事实一致，第二段按目标语言习惯写，不要逐字硬译；"
            f"**每段各自控制在 {spec.length_text} 以内**（平台按每段计字数，不是两段合并）；"
            "标签只在末尾出现一次，用第一段的语言。"
        )
        if "zh" in (first, second):
            lines.append(
                "【中文母版】两段里已经有一段中文：text_zh 就填那段中文（原文照抄，不要重写）。"
            )
        else:
            lines.append(
                "【中文母版】另外给出一份**中文母版** text_zh：把两段正文的中文意思写成一版"
                "（供公司内部审校与复用，不随帖发布）；数字、顺序与正文一致，不要另写更夸张的版本。"
            )
        fields.append("text_alt（第二段完整正文）")
        fields.append("text_zh（中文母版）")
        if spec.needs_first_comment:
            fields.append("first_comment（第一条评论；用第一段语言，链接用 [link] 占位）")
    else:
        lang = language or spec.language
        if lang == "ru":
            lines.append(
                "【语言】正文用俄语；同时给出一份**中文母版** text_zh"
                "（正文的中文直译，供公司内部审校与复用，不对外发布）"
            )
        elif lang == "zh":
            lines.append(
                "【语言】正文用**简体中文**（面向能读中文的客户/渠道）；"
                "text_zh 可留空——正文本身就是中文母版"
            )
        else:
            lines.append(
                "【语言】正文用英语；同时给出一份**中文母版** text_zh"
                "（正文的中文直译，供公司内部审校与复用，不对外发布）"
            )
    if profile is not None:
        lines.append(f"【该平台素材口径】画幅 {profile.aspect}，{profile.shot_count}，{profile.form}")
    for rule in spec.style_rules:
        lines.append(f"- {rule}")
    if bilingual is None:
        lang = language or spec.language
        if lang != "zh":
            lines.append(
                "中文母版与正文一一对应：意思、顺序、数字都照正文来，不要另写一版更夸张的中文。"
            )
            fields.append("text_zh（中文母版）")
        if spec.needs_first_comment:
            fields.append("first_comment（第一条评论；链接用 [link] 占位）")
    lines.append("")
    lines.append("只输出 JSON，字段：" + "、".join(fields) + "。")
    return "\n".join(lines)


def _material_brief(materials: Iterable[Any]) -> str:
    """把选中的素材压成"只含可见事实"的素材清单，喂给模型。"""
    rows: list[str] = []
    for index, item in enumerate(materials, start=1):
        category = getattr(item, "category", "") or ""
        summary = getattr(item, "summary", "") or ""
        keywords = " / ".join(getattr(item, "keywords", ()) or ())
        file_name = getattr(item, "file_name", "")
        parts = [f"{index}. 文件 {file_name}", f"品类 {category}", f"画面 {summary}"]
        if keywords:
            parts.append(f"关键词 {keywords}")
        rows.append("｜".join(part for part in parts if part))
    return "\n".join(rows) if rows else "（未提供素材）"


def _payload(
    config: VisionConfig,
    instructions: str,
    prompt: str,
    *,
    max_tokens: int = CAPTION_MAX_TOKENS,
    reasoning_effort: str = CAPTION_REASONING_EFFORT,
) -> dict[str, Any]:
    """纯文本调用：两种 API 形态各拼一份载荷。"""
    if config.api_style == "responses":
        payload: dict[str, Any] = {
            "model": config.model,
            "instructions": instructions,
            "input": [
                {"role": "user", "content": [{"type": "input_text", "text": prompt}]}
            ],
        }
        if reasoning_effort:
            payload["reasoning"] = {"effort": reasoning_effort}
        if max_tokens > 0:
            payload["max_output_tokens"] = max_tokens
        return payload
    payload = {
        "model": config.model,
        "temperature": 0.4,
        "messages": [
            {"role": "system", "content": instructions},
            {"role": "user", "content": prompt},
        ],
    }
    if max_tokens > 0:
        payload["max_tokens"] = max_tokens
    return payload


def _extract_text(body: dict[str, Any], api_style: str) -> str:
    if api_style == "responses":
        chunks: list[str] = []
        for item in body.get("output") or []:
            if not isinstance(item, dict) or item.get("type") != "message":
                continue
            for part in item.get("content") or []:
                if isinstance(part, dict) and part.get("type") in ("output_text", "text"):
                    chunks.append(str(part.get("text") or ""))
        if not chunks and isinstance(body.get("output_text"), str):
            chunks.append(body["output_text"])
        return "".join(chunks)
    content = body["choices"][0]["message"]["content"]
    return content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)


def _check_first_comment(
    spec: CaptionSpec, checks: Iterable[CaptionCheck], first_comment: str
) -> tuple[tuple[CaptionCheck, ...], tuple[str, ...]]:
    """``needs_first_comment`` 以前只写进提示词、从不校验；这里补一条显式检查。"""
    items = tuple(checks)
    if not spec.needs_first_comment or first_comment.strip():
        return items, ()
    return (
        items
        + (
            CaptionCheck(
                "首条评论",
                False,
                "该平台建议把链接/补充说明放首条评论，但模型没有返回 first_comment，发布前请补。",
            ),
        ),
        ("缺少首条评论（first_comment），发布前请人工补一条。",),
    )


def generate_caption(
    config: VisionConfig,
    *,
    platform: str,
    materials: Iterable[Any],
    client: Any | None = None,
    extra_note: str = "",
    language: str | None = None,
    bilingual: bool = False,
    pair: tuple[str, str] | None = None,
) -> CaptionResult:
    """按平台规格生成短文，并返回校验结果。

    ``materials`` 是已召回的素材（``MediaAsset`` 或 ``RecallPick`` 均可，
    只要有 ``file_name`` / ``category`` / ``summary`` / ``keywords``）。

    ``language`` 是正文语言（``en`` / ``zh`` / ``ru``），默认跟随平台规格
    （LinkedIn/Facebook/TikTok 英语、VK 俄语）；传中文即生成中文正文。

    ``bilingual`` 为真时生成**双语帖**：同一帖里先写第一段、空一行再写第二段。
    ``pair`` 指定两段的语言 ``(第一段, 第二段)``，可任选 ``en`` / ``zh`` / ``ru``，
    两段不能相同；不传 ``pair`` 时按旧规则取中英——``language`` 选中文则中文在前，
    其余英文在前。
    """
    spec = caption_spec(platform)
    if spec is None:
        raise ValueError(f"不支持的平台：{platform!r}（可选：{', '.join(CAPTION_SPECS)}）")
    lang = (language or spec.language or "").strip().lower()
    if lang not in CAPTION_LANGUAGES:
        allowed = "、".join(f"{key}（{label}）" for key, label in CAPTION_LANGUAGES.items())
        raise ValueError(f"不支持的短文语言：{language!r}（可选：{allowed}）")
    first = second = ""
    if bilingual or pair:
        if pair:
            first = str(pair[0] or "").strip().lower()
            second = str(pair[1] or "").strip().lower()
            for item in (first, second):
                if item not in CAPTION_LANGUAGES:
                    allowed = "、".join(
                        f"{key}（{label}）" for key, label in CAPTION_LANGUAGES.items()
                    )
                    raise ValueError(f"不支持的短文语言：{item!r}（可选：{allowed}）")
        else:
            # 默认语言对跟随正文语言：中文帖中→英，俄语帖（VK）俄→中（中文母版），
            # 其余英→中。VK 是唯一的俄语平台，不能默认退回英中。
            first, second = {
                "zh": ("zh", "en"),
                "ru": ("ru", "zh"),
            }.get(lang, ("en", "zh"))
        if first == second:
            raise ValueError("双语的两段语言不能相同，请换一种语言。")
        bilingual = True
    if not config.enabled:
        raise ValueError("未配置视觉模型 Key，无法生成短文（见 .env 的 PULSE_VISION_API_KEY）。")

    primary = first if bilingual else lang
    secondary = second if bilingual else ""
    profile = platform_profile(spec.key)
    instructions = build_caption_instructions(
        spec,
        profile,
        language=lang,
        bilingual=(primary, secondary) if bilingual else None,
    )
    if bilingual:
        head = (
            f"请按 {spec.name} 的模式写这一帖的**双语**短文："
            f"第一段用{CAPTION_LANGUAGES[primary]}，空一行后第二段用{CAPTION_LANGUAGES[secondary]}。"
        )
        if primary == secondary:
            raise ValueError("双语的两段语言不能相同，请换一种语言。")
    else:
        head = f"请按 {spec.name} 的模式写这一帖的短文，正文语言：{CAPTION_LANGUAGES[lang]}。"
    prompt_parts = [
        head,
        "",
        "本次选用的素材（这些是唯一的可用事实来源）：",
        _material_brief(materials),
    ]
    if extra_note.strip():
        prompt_parts += ["", f"补充要求：{extra_note.strip()}"]
    prompt_parts += ["", "只输出 JSON，不要输出任何解释。"]

    limit = config.caption_max_tokens or CAPTION_MAX_TOKENS
    prompt = "\n".join(prompt_parts)
    body = post_json(config, _payload(config, instructions, prompt, max_tokens=limit), client=client)
    try:
        check_response_complete(body)
    except OutputTruncatedError:
        # 短文更长、思考更久，同样给它一次放大预算的机会
        body = post_json(
            config,
            _payload(config, instructions, prompt, max_tokens=escalated_budget(limit)),
            client=client,
        )
        check_response_complete(body)
    parsed = _loads_json_object(_extract_text(body, config.api_style))

    text = str(parsed.get("text") or "").strip()
    if not text:
        raise ValueError("模型没有返回正文")
    raw_tags = parsed.get("hashtags") or []
    if isinstance(raw_tags, str):
        raw_tags = raw_tags.replace(",", " ").split()
    hashtags = tuple(
        tag if tag.startswith("#") else f"#{tag}"
        for tag in (str(item).strip() for item in raw_tags)
        if tag
    )
    alt = str(parsed.get("text_alt") or "").strip() if bilingual else ""
    warnings: list[str] = []
    if bilingual and not alt:
        # 模型可能把两段直接写进了 text：按空行拆一次，能拆开就用。
        # 拆分条件按"每一段是否像对应语言"判断，而不是"含拉丁字母"——
        # 俄→中双语里一个拉丁字母都没有，旧条件会让俄语段永远拆不开。
        parts = [part.strip() for part in re.split(r"\n\s*\n", text) if part.strip()]
        if (
            len(parts) >= 2
            and _segment_matches(primary, parts[0])
            and _segment_matches(secondary, parts[1])
        ):
            text = parts[0]
            alt = "\n\n".join(parts[1:])
        elif (
            len(parts) >= 2
            and _segment_matches(primary, parts[1])
            and _segment_matches(secondary, parts[0])
        ):
            warnings.append(
                f"模型把两段顺序写反了（第一段不是{CAPTION_LANGUAGES[primary]}），已按语言顺序重排。"
            )
            text = parts[1]
            alt = parts[0]
        else:
            warnings.append("模型没有单独返回第二语言正文（text_alt），本次只得到一段。")
    if bilingual and alt and not _segment_matches(primary, text):
        if _segment_matches(secondary, text) and _segment_matches(primary, alt):
            # 两段都给了但顺序反了：按语言兑换回来
            text, alt = alt, text
            warnings.append(
                f"模型把两段顺序写反了（第一段不是{CAPTION_LANGUAGES[primary]}），已按语言顺序互换。"
            )
        else:
            warnings.append(
                f"第一段看起来不是{CAPTION_LANGUAGES[primary]}，请人工复核双语段序。"
            )
    if bilingual and alt:
        published = f"{text}\n\n{alt}"
        zh_part = text if primary == "zh" else (alt if secondary == "zh" else "")
        if not zh_part:
            # 两段都不含中文：模型会给一份独立的中文母版（校验缺失时统一提示）
            zh_part = str(parsed.get("text_zh") or "").strip()
        checks, more_warnings = validate_caption(
            spec,
            published,
            hashtags,
            zh_part,
            languages=(primary, secondary),
            segment_lengths=(text, alt),
        )
        warnings += list(more_warnings)
        first_comment = str(parsed.get("first_comment") or "").strip()
        checks, comment_warnings = _check_first_comment(spec, checks, first_comment)
        warnings += list(comment_warnings)
        return CaptionResult(
            platform=spec.key,
            language=primary,
            text=published,
            hashtags=hashtags,
            first_comment=first_comment,
            text_zh=zh_part,
            text_alt=alt,
            alt_language=secondary,
            checks=checks,
            warnings=tuple(warnings),
        )
    # 中文母版：所有平台都要（不只是 VK）。旧提示词会回 text_en，兜一下，
    # 免得模型按旧字段名作答时母版整个丢失。
    text_zh = str(parsed.get("text_zh") or parsed.get("text_en") or "").strip()
    if lang == "zh" and not text_zh:
        # 正文即中文母版，避免界面/导出里的"中文对照"空着
        text_zh = text
    checks, more_warnings = validate_caption(spec, text, hashtags, text_zh, language=lang)
    warnings += list(more_warnings)
    first_comment = str(parsed.get("first_comment") or "").strip()
    checks, comment_warnings = _check_first_comment(spec, checks, first_comment)
    warnings += list(comment_warnings)
    return CaptionResult(
        platform=spec.key,
        language=lang,
        text=text,
        hashtags=hashtags,
        first_comment=first_comment,
        text_zh=text_zh,
        checks=checks,
        warnings=tuple(warnings),
    )
