"""素材描述自动生成（所有者：root）。

控制台不再要求用户手填描述：选定图片后自动生成"摘要 / 细节 / 关键词"。

两条路径：

1. **视觉模型**（首选）：配置 ``PULSE_VISION_API_KEY`` 后，调用 OpenAI 兼容的
   多模态接口识别画面内容，输出与既有 RAG 描述一致的 JSON。
2. **基础信息**（兜底）：未配置模型时，仅用文件名、拍摄时间、图片尺寸、
   品类等**可见事实**拼装描述，并明确提示"画面内容待补充"。

铁律（AGENTS.md §3.7 不伪造数据）：禁止推测材质牌号、公差、单重、月产能等
画面不可见参数；模型若输出了这类数值，会被 ``find_unverified_claims`` 标出并
作为警告返回，交由人工确认。
"""

from __future__ import annotations

import base64
import json
import os
import re
import struct
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from pulse.services.media.categories import (
    CategoryCatalog,
    resolve_category,
)
from pulse.services.media.review import MODEL_FLAG_FIELDS, normalize_keys
from pulse.services.media.psd import (
    DEFAULT_MAX_SIDE as PSD_MAX_SIDE,
    UnsupportedPsdError,
    is_psd,
    is_psd_name,
    read_header as read_psd_header,
    to_png as psd_to_png,
)

VIDEO_SUFFIXES = (".mp4", ".mov", ".avi", ".mkv", ".webm")

#: 网络抖动只重试这一次（超时 / 连接中断 / 网关 5xx），第二遍仍失败就如实报错。
#: 实测"上传大图超时"会让识别直接退回基础描述、进而入不了库，重试一次能挡掉多数偶发。
RETRY_ATTEMPTS = 2
RETRY_BACKOFF_S = 1.0
RETRYABLE_STATUS: frozenset[int] = frozenset({429, 500, 502, 503, 504})

SYSTEM_PROMPT = (
    "你是工业铸件外贸企业的素材编目员。请只根据图片中**肉眼可见**的内容写中文描述。"
    "严禁推测或编造材质牌号、公差、单重、月产能、检测结果、客户名称等画面不可见的信息；"
    "看不见就写看不见。描述风格与既有素材库一致：先一句话概括，再补充细节与工艺阶段特征。"
    "只输出 JSON，字段为 summary（一句话摘要，40 字以内）、details（细节说明，120-260 字）、"
    "keywords（3-8 个中文关键词数组）。"
    "另外三个布尔字段只判画面里有没有：has_third_party_mark（别家商标、铭牌、水印或他人图纸）、"
    "has_customer_doc（客户文件：客户图纸、程序屏、订单标签、工装图纸）、"
    "has_safety_issue（防护缺失：机床/砂轮/切割护罩打开、没戴护目镜或耳塞、"
    "吊装物下方站人、没穿劳保鞋、电线裸露）。"
    "看不清或不确定一律写 false，不要靠猜。"
)

#: 视频抽帧后的额外说明：让模型知道这几张图是"一段连续画面"，不是几张独立照片
VIDEO_PROMPT_NOTE = (
    "\n这次给你的是**同一段视频**按时间顺序抽出的若干张画面，不是几张互不相关的照片。"
    "请把它们当成一段连续画面来写：说清拍的是什么对象、处在哪个工序或场景、"
    "画面里有谁在做什么动作。如果各帧看不出明显变化，就说明这是同一场景的连续拍摄。"
)

#: 让模型顺带判定品类；具体清单在运行时拼进去
CATEGORY_PROMPT_SUFFIX = (
    "\nJSON 里还要有 process 与 sub_process 两个字段，记录该素材的品类。"
    "**只能从下面这份既有品类清单里选，不要自创**：{catalog}。"
    "判断依据是画面里实际拍到的东西（工件形态、所处工序、拍摄场景），不是文件名。"
    "确实判断不了时，两个字段都填空字符串。"
)


def build_system_prompt(catalog: CategoryCatalog | None = None, *, video: bool = False) -> str:
    """拼出系统提示词；没有品类目录、也不是视频时，就是基础提示词。"""
    prompt = SYSTEM_PROMPT + (VIDEO_PROMPT_NOTE if video else "")
    if catalog:
        prompt += CATEGORY_PROMPT_SUFFIX.format(catalog=catalog.prompt_text())
    return prompt

#: 画面不可见、但常被模型"猜"出来的参数类表述
_CLAIM_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(HT|QT|GG|ZG)\s?\d{3,4}"),
    re.compile(r"\d+(\.\d+)?\s?(吨|t|kg|公斤|mm|毫米|MPa|bar|m³|立方米)"),
    re.compile(r"(公差|精度|产能|月产|单重|牌号|探伤|合格证|ISO\s?\d{4,5})"),
)


@dataclass(frozen=True)
class ImageInfo:
    """图片基础信息（只解析文件头，不依赖第三方图像库）。"""

    fmt: str
    width: int | None = None
    height: int | None = None

    @property
    def orientation(self) -> str:
        if not self.width or not self.height:
            return "未知构图"
        if self.width > self.height:
            return "横向构图"
        if self.width < self.height:
            return "竖向构图"
        return "方图"

    @property
    def size_text(self) -> str:
        if not self.width or not self.height:
            return "分辨率未知"
        return f"{self.width}×{self.height} {self.orientation}"


@dataclass(frozen=True)
class Description:
    """自动生成的素材描述。"""

    summary: str
    details: str
    keywords: tuple[str, ...]
    source: str  # vision | heuristic
    warnings: tuple[str, ...] = field(default=())
    process: str = ""
    sub_process: str = ""
    category_source: str = ""  # vision | keyword | manual | heuristic | none
    #: 命中的复核标记键（third_party_mark / customer_doc / safety_issue），只提示不阻断入库
    review_flags: tuple[str, ...] = field(default=())


def find_unverified_claims(text: str) -> tuple[str, ...]:
    """找出疑似"画面不可见参数"的表述，供人工确认。"""
    hits: list[str] = []
    for pattern in _CLAIM_PATTERNS:
        for match in pattern.finditer(text or ""):
            token = match.group(0).strip()
            if token and token not in hits:
                hits.append(token)
    return tuple(hits)


def probe_image(data: bytes) -> ImageInfo:
    """解析 PNG / JPEG / GIF / BMP / WebP 的尺寸。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        width, height = struct.unpack(">II", data[16:24])
        return ImageInfo("png", width, height)
    if is_psd(data):
        # PSD 的尺寸在文件头里；解不出来的（32 位、ZIP 压缩等）也不在这里报错，
        # 兜底描述只需要"能写的就写、写不了就留空"。
        try:
            header = read_psd_header(data)
        except UnsupportedPsdError:
            return ImageInfo("psd")
        return ImageInfo("psd", header.width, header.height)
    if data.startswith(b"GIF8") and len(data) >= 10:
        width, height = struct.unpack("<HH", data[6:10])
        return ImageInfo("gif", width, height)
    if data.startswith(b"BM") and len(data) >= 26:
        width, height = struct.unpack("<ii", data[18:26])
        return ImageInfo("bmp", abs(width), abs(height))
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP" and data[12:16] == b"VP8X":
        width = int.from_bytes(data[24:27], "little") + 1
        height = int.from_bytes(data[27:30], "little") + 1
        return ImageInfo("webp", width, height)
    if data.startswith(b"\xff\xd8"):
        return _probe_jpeg(data)
    return ImageInfo("unknown")


def _probe_jpeg(data: bytes) -> ImageInfo:
    index = 2
    while index + 9 < len(data):
        if data[index] != 0xFF:
            index += 1
            continue
        marker = data[index + 1]
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            index += 2
            continue
        segment_length = int.from_bytes(data[index + 2 : index + 4], "big")
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height = int.from_bytes(data[index + 5 : index + 7], "big")
            width = int.from_bytes(data[index + 7 : index + 9], "big")
            return ImageInfo("jpeg", width, height)
        index += 2 + max(segment_length, 2)
    return ImageInfo("jpeg")


def parse_capture_time(file_name: str) -> datetime | None:
    """从常见命名中提取拍摄时间：IMG_20250914_091930 / mmexport1654645028396。"""
    match = re.search(r"(20\d{2})(\d{2})(\d{2})[_\-]?(\d{2})(\d{2})(\d{2})?", file_name)
    if match:
        year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
        try:
            return datetime(year, month, day)
        except ValueError:
            return None
    epoch = re.search(r"(1[0-9]{12})", file_name)
    if epoch:
        try:
            return datetime.fromtimestamp(int(epoch.group(1)) / 1000)
        except (OSError, ValueError, OverflowError):
            return None
    return None


def read_env_file(path: Path) -> dict[str, str]:
    """读取 ``.env`` 形式的键值对（``KEY=VALUE``，支持 ``#`` 注释）。"""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def heuristic_describe(
    data: bytes, *, file_name: str, process: str, sub_process: str
) -> Description:
    """兜底描述：只用可见事实，不编造画面内容。"""
    info = probe_image(data)
    captured = parse_capture_time(file_name)
    category = f"{process}-{sub_process}" if sub_process else process
    keywords: list[str] = [item for item in (process, sub_process) if item]
    if captured:
        keywords.append(f"{captured.year}年")
    summary = f"{category}类实拍素材（{info.size_text}）"
    detail_parts = [
        f"本图由素材库控制台自动登记：品类 {process}/{sub_process}，源文件 {file_name}，"
        f"图片格式 {info.fmt.upper()}，{info.size_text}。",
    ]
    if captured:
        detail_parts.append(f"按文件名推断拍摄日期为 {captured.date().isoformat()}。")
    detail_parts.append("画面内容描述尚未生成：当前未配置视觉识别模型，请人工补充或配置后重新生成。")
    warnings = ["未配置视觉识别模型：描述仅含文件与规格信息，画面内容待补充。"]
    return Description(
        summary=summary,
        details="".join(detail_parts),
        keywords=tuple(dict.fromkeys(keywords)),
        source="heuristic",
        warnings=tuple(warnings),
        process=process,
        sub_process=sub_process,
        category_source="heuristic",
    )


@dataclass(frozen=True)
class VisionConfig:
    """视觉模型配置。

    默认对接 OpenCode Go（Responses API）；任何 OpenAI 兼容端点都可通过
    ``PULSE_VISION_BASE_URL`` + ``PULSE_VISION_API_STYLE`` 覆盖。
    """

    base_url: str = "https://opencode.ai/zen/go/v1"
    api_key: str = ""
    model: str = "deepseek-v4.1-flash"
    api_style: str = "responses"  # responses | chat
    #: 45 秒对大图偏紧：11MB 实拍图实测 13 秒，网络慢一点就会超时退回。
    #: 超时属于可重试错误，但把默认值放宽能从源头减少这类失败。
    timeout_s: float = 90.0
    session: str = "pulse-media-library"
    #: 描述输出上限。实测思考平均 680、最多 1199，输出最多 1429；
    #: 旧上限 2,000 只剩不到 40% 余量，复杂画面一越界就是"正文为空、入不了库"。
    #: 注意：这只是上限而非收费项，调大不会增加正常调用的成本。
    max_output_tokens: int = 4000
    #: 短文比描述长得多，且模型会先"思考"占掉大量输出预算，所以单独放宽
    caption_max_tokens: int = 8000
    #: 视频抽几帧、抽多宽。实测 4 帧 @768px 的输入 token（1,184）
    #: 与一张原图（1,170）基本持平；1280px 会涨到 3,008。
    video_frames: int = 4
    video_frame_width: int = 768

    @property
    def enabled(self) -> bool:
        return bool(self.api_key.strip())

    @property
    def endpoint(self) -> str:
        suffix = "/responses" if self.api_style == "responses" else "/chat/completions"
        return f"{self.base_url.rstrip('/')}{suffix}"


#: 推荐模型（2026-09-11 实测可识图）
RECOMMENDED_VISION_MODEL = "deepseek-v4.1-flash"

#: 备选模型（同为 OpenCode Go 上可识图的模型）
FALLBACK_VISION_MODEL = "deepseek-v4-flash-vision-exp"

#: 拿它们识图必然失败的模型：或只有文本输入能力，或只在中国区托管且需显式开通
TEXT_ONLY_MODELS: frozenset[str] = frozenset(
    {"deepseek-v4-flash", "deepseek-v4-pro", "deepseek-flash"}
)


class TextOnlyModelError(ValueError):
    """当前配置的模型不支持图片输入（或未开通）。"""


class OutputTruncatedError(ValueError):
    """模型输出被 ``max_output_tokens`` 截断。

    这个模型是推理模型：它先"思考"很长一段，思考也算输出 token。
    预算不够时思考就把额度吃光，正文一个字都出不来（``status=incomplete``）。
    单独建一个异常类型，好让调用方**用更大的预算重试**，而不是直接放弃。
    """


class VisionAPIError(RuntimeError):
    """视觉接口返回错误，已解析服务端原文并附上中文处理建议。"""

    def __init__(
        self,
        status: int,
        provider_type: str = "",
        provider_message: str = "",
        hint: str = "",
    ) -> None:
        self.status = status
        self.provider_type = provider_type
        self.provider_message = provider_message
        self.hint = hint
        parts = [f"视觉接口返回 HTTP {status}"]
        if provider_type:
            parts.append(f"错误类型 {provider_type}")
        if provider_message:
            parts.append(f"服务端原文：{provider_message}")
        if hint:
            parts.append(f"处理建议：{hint}")
        super().__init__("；".join(parts))


#: OpenCode Go 的已知错误类型 → 中文处理建议
_PROVIDER_HINTS: dict[str, str] = {
    "MissingSessionID": (
        "本项目已自动附带 x-opencode-session 请求头；若仍报此错，"
        "请在 .env 里手动设置 PULSE_VISION_SESSION 为任意非空字符串。"
    ),
    "RegionError": (
        "该模型只在中国区托管且需要显式开通，请改用 "
        f"{RECOMMENDED_VISION_MODEL}。"
    ),
}

#: HTTP 状态码 → 中文处理建议（未被错误类型覆盖时使用）
_STATUS_HINTS: dict[int, str] = {
    401: "API Key 无效或已过期，请重新复制 PULSE_VISION_API_KEY。",
    403: "密钥无该模型的调用权限，或模型需要先在 OpenCode 后台开通。",
    404: "接口地址或模型名不对，请核对 PULSE_VISION_BASE_URL 与 PULSE_VISION_MODEL。",
    429: "调用过于频繁或额度用尽，请稍后再试。",
}

#: 上游"订阅/付款"类故障的关键词。实测 2026-10-16 的一次真实故障：
#: 返回 HTTP 403，服务端原文是 "Your Go subscription ended because its payment
#: method needs authorization"，但状态码层面看就是 403——如果只按状态码给建议，
#: 会让人以为是"密钥没权限"，跑去重新配 Key（白折腾）。
#: 所以先看服务端原文，是订阅/付款问题就直说订阅/付款问题。
_BILLING_KEYWORDS: tuple[str, ...] = (
    "subscription ended",
    "subscription expired",
    "subscribe again",
    "payment method",
    "billing",
    "insufficient",
    "no credit",
    "credit balance",
    "quota exceeded",
    "renew",
    "欠费",
    "订阅已到期",
    "余额不足",
)

_BILLING_HINT = (
    "这是**上游账号的订阅/付款状态**问题，不是密钥权限问题："
    "请在 OpenCode 控制台重新订阅或授权付款方式，然后重试自检。"
)


def billing_issue_reason(provider_message: str) -> str:
    """服务端原文是否属于"订阅/付款"类故障；是则返回命中的关键词，否则空串。

    单独抽成函数是为了可测与可复用：自检（本模块）与入库失败提示都用它判断，
    避免两处各写一套关键词。
    """
    lowered = (provider_message or "").lower()
    for keyword in _BILLING_KEYWORDS:
        if keyword.lower() in lowered:
            return keyword
    return ""


def _first_url(text: str) -> str:
    """从服务端原文里抠出第一个 http(s) 链接（续订页往往就在这里）。"""
    match = re.search(r"https?://[^\s，。；)）]+", text or "")
    return match.group(0).rstrip(".,;") if match else ""


def _provider_error_of(response: Any) -> tuple[str, str]:
    """从错误响应里取出 ``(错误类型, 服务端原文)``。"""
    try:
        body = response.json()
    except Exception:  # noqa: BLE001 - 非 JSON 响应退回纯文本
        return "", (getattr(response, "text", "") or "").strip()[:300]
    if not isinstance(body, dict):
        return "", str(body)[:300]
    error = body.get("error")
    if isinstance(error, dict):
        return str(error.get("type") or ""), str(error.get("message") or "")
    if isinstance(error, str):
        return "", error
    return "", (body.get("message") or json.dumps(body, ensure_ascii=False))[:300]


def _hint_for(status: int, provider_type: str, provider_message: str = "") -> str:
    """按"错误类型 → 订阅/付款原文 → 状态码"的优先级给处理建议。"""
    known = _PROVIDER_HINTS.get(provider_type)
    if known:
        return known
    if billing_issue_reason(provider_message):
        url = _first_url(provider_message)
        return _BILLING_HINT + (f" 续订入口：{url}" if url else "")
    if status == 402:
        return _BILLING_HINT
    return _STATUS_HINTS.get(status, "")


def check_response_complete(body: dict[str, Any]) -> None:
    """Responses API 返回 incomplete 时正文往往是空的，这里把原因说明白。

    实测（2026-09-11）deepseek-v4.1-flash 是推理模型：写一篇 LinkedIn 短文时
    思考就吃掉 4,000 tokens，把输出预算耗尽、正文一个字都没出。只报
    "返回内容不是 JSON" 完全没法排查，所以在这里单独拦一道。

    Chat Completions 没有 ``status`` 字段，截断只体现在 ``finish_reason == "length"``；
    两类响应都走这一道检查，否则 ``PULSE_VISION_API_STYLE=chat`` 时截断永远检测不到。
    """
    choices = body.get("choices") or []
    finish_reason = ""
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        finish_reason = str(choices[0].get("finish_reason") or "")
    status = str(body.get("status") or "")
    if status != "incomplete" and finish_reason != "length":
        return
    reason = (body.get("incomplete_details") or {}).get("reason") or (
        "max_output_tokens" if finish_reason == "length" else "unknown"
    )
    usage = body.get("usage") or {}
    details = usage.get("output_tokens_details") or usage.get("completion_tokens_details") or {}
    reasoning = details.get("reasoning_tokens") if isinstance(details, dict) else None
    if finish_reason == "length":
        # chat 模式的 usage 用 completion_tokens 表达输出量
        output = usage.get("output_tokens", usage.get("completion_tokens"))
        raise OutputTruncatedError(
            f"模型输出被上限截断（共用 {output} tokens，其中思考 {reasoning} tokens），"
            "没能写出完整正文。请调大输出预算或降低思考强度后重试。"
        )
    if reason == "max_output_tokens":
        raise OutputTruncatedError(
            f"模型输出被上限截断（共用 {usage.get('output_tokens')} tokens，"
            f"其中思考 {reasoning} tokens），没能写出正文。"
            "请调大输出预算或降低思考强度后重试。"
        )
    raise ValueError(f"模型返回不完整（原因：{reason}）")


def escalated_budget(limit: int, *, cap: int = 16000) -> int:
    """被截断后放大预算重试用。

    实测（2026-09-11，12 张真实实拍图）：思考 token 平均 680、最多 1199，
    输出 token 最多 1429。看似离 2,000 的旧上限还有余量，但画面更复杂时很容易越界，
    一越界就是"正文为空 → 退回基础描述 → 入不了库"。所以留足冗余。
    """
    if limit <= 0:
        return 8000
    # 不能比原预算小：配置的预算已经超过 cap 时，"放大"反而会缩水。
    return max(limit, min(max(limit * 3, limit + 4000), cap))


def vision_model_supports_images(model: str) -> bool:
    return model.strip() not in TEXT_ONLY_MODELS


#: 供应商声明的模型能力缓存（key: (base_url, model)）。
#: 值为 ``(modalities, expires_at)``；查不到时只记 60 秒——2026-11-19 实测：启动时一次
#: 临时网络故障把 None 缓存了整个进程，控制台从此一直说「模型不能识图」、上传被挡死。
_MODEL_MODALITIES_CACHE: dict[tuple[str, str], tuple[tuple[str, ...] | None, float]] = {}

#: 「查不到能力」结果的重试间隔（秒）。成功的查询结果永久缓存。
MODALITIES_RETRY_SECONDS = 60.0

#: 端点上"声明支持图片输入"的模型名单（key: base_url）。同样只对失败结果设 60 秒过期。
_IMAGE_MODELS_CACHE: dict[str, tuple[tuple[str, ...] | None, float]] = {}


def provider_model_modalities(
    config: "VisionConfig", *, client: Any | None = None, timeout_s: float = 20.0
) -> tuple[str, ...] | None:
    """问供应商：这个模型能吃哪些输入模态（OpenAI 兼容的 `GET /models`）。

    返回 ``("text", "image", ...)``；查不到（没有该端点、响应里没有这个模型、
    或响应里没有 `input_modalities` 字段）返回 ``None``。

    **为什么要问供应商**：名称白名单是"某一家供应商的经验"，跨供应商不能套用。
    2026-10-16 实测踩过这个坑：OpenCode Go 的 `deepseek-flash` 是纯文本模型，
    而 DeepSeek 官方的 `deepseek-flash` 就是 V4.1-Flash，`input_modalities` 明确含 `image`。
    只看名字会把后者误判成"不能识图"，把整个素材库的上传挡死。
    """
    key = (config.base_url.rstrip("/"), config.model.strip().lower())
    now = time.monotonic()
    cached = _MODEL_MODALITIES_CACHE.get(key)
    if cached is not None:
        value, expires_at = cached
        if value is not None or now < expires_at:
            return value

    import httpx

    url = f"{key[0]}/models"
    headers = {
        "Authorization": f"Bearer {config.api_key}",
        "x-opencode-session": config.session or "pulse-media-library",
    }
    modalities: tuple[str, ...] | None = None
    try:
        if client is not None:
            response = client.get(url, headers=headers, timeout=timeout_s)
        else:
            response = httpx.get(url, headers=headers, timeout=timeout_s)
        if response.status_code == 200:
            body = response.json()
            for item in (body or {}).get("data") or []:
                if not isinstance(item, dict):
                    continue
                if str(item.get("id", "")).strip().lower() != key[1]:
                    continue
                declared = item.get("input_modalities")
                if isinstance(declared, list):
                    modalities = tuple(str(value) for value in declared)
                break
    except Exception:  # noqa: BLE001 - 能力查询是"尽力而为"，失败就退回本地名单
        modalities = None
    _MODEL_MODALITIES_CACHE[key] = (
        modalities,
        float("inf") if modalities is not None else time.monotonic() + MODALITIES_RETRY_SECONDS,
    )
    return modalities


def provider_image_models(
    config: "VisionConfig", *, client: Any | None = None, timeout_s: float = 20.0
) -> tuple[str, ...] | None:
    """该端点声明可识图的模型名（失败返回 ``None``，用于把"网络失败"和"模型不支持"分开）。"""
    base = config.base_url.rstrip("/")
    now = time.monotonic()
    cached = _IMAGE_MODELS_CACHE.get(base)
    if cached is not None:
        value, expires_at = cached
        if value is not None or now < expires_at:
            return value

    import httpx

    names: tuple[str, ...] | None = None
    try:
        headers = {
            "Authorization": f"Bearer {config.api_key}",
            "x-opencode-session": config.session or "pulse-media-library",
        }
        if client is not None:
            response = client.get(f"{base}/models", headers=headers, timeout=timeout_s)
        else:
            response = httpx.get(f"{base}/models", headers=headers, timeout=timeout_s)
        if response.status_code == 200:
            entries = (response.json() or {}).get("data") or []
            found: list[str] = []
            for item in entries:
                if not isinstance(item, dict):
                    continue
                declared = item.get("input_modalities")
                if isinstance(declared, list) and "image" in {
                    str(value).strip().lower() for value in declared
                }:
                    name = str(item.get("id", "")).strip()
                    if name:
                        found.append(name)
            names = tuple(found)
    except Exception:  # noqa: BLE001 - 查询失败要如实说"查不到"，而不是"不支持"
        names = None
    _IMAGE_MODELS_CACHE[base] = (
        names,
        float("inf") if names is not None else time.monotonic() + MODALITIES_RETRY_SECONDS,
    )
    return names


def model_supports_images(config: "VisionConfig", *, client: Any | None = None) -> bool:
    """模型是否能识图：先看本地名单，本地判否时再问供应商。

    顺序是刻意的：本地名单命中就不用发网络请求（每张图都问一次会拖慢入库），
    只有本地说"不行"时才去核对——本地名单可能过时，也可能只是别家供应商的口径。
    """
    if vision_model_supports_images(config.model):
        return True
    modalities = provider_model_modalities(config, client=client)
    if modalities is None:
        return False
    return "image" in {item.strip().lower() for item in modalities}


def MODEL_MODALITIES_CACHE_CLEAR() -> None:
    """清空能力缓存（测试与"刚换了 Key/端点"时用）。"""
    _MODEL_MODALITIES_CACHE.clear()
    _IMAGE_MODELS_CACHE.clear()


def vision_config_from_env(root: Path | None = None) -> VisionConfig:
    """从环境变量（或仓库根 .env）读取视觉模型配置。"""
    file_values = read_env_file((root or Path.cwd()) / ".env")

    def pick(name: str, default: str) -> str:
        return os.environ.get(name) or file_values.get(name) or default

    raw_timeout = pick("PULSE_VISION_TIMEOUT", "90")
    try:
        timeout = float(raw_timeout)
    except ValueError:
        timeout = 90.0
    raw_tokens = pick("PULSE_VISION_MAX_TOKENS", "4000")
    try:
        max_tokens = int(raw_tokens)
    except ValueError:
        max_tokens = 4000
    raw_caption_tokens = pick("PULSE_CAPTION_MAX_TOKENS", "8000")
    try:
        caption_tokens = int(raw_caption_tokens)
    except ValueError:
        caption_tokens = 8000
    raw_frames = pick("PULSE_VIDEO_FRAMES", "4")
    try:
        video_frames = max(1, int(raw_frames))
    except ValueError:
        video_frames = 4
    raw_frame_width = pick("PULSE_VIDEO_FRAME_WIDTH", "768")
    try:
        frame_width = max(64, int(raw_frame_width))
    except ValueError:
        frame_width = 768
    return VisionConfig(
        base_url=pick("PULSE_VISION_BASE_URL", "https://opencode.ai/zen/go/v1").rstrip("/"),
        api_key=pick("PULSE_VISION_API_KEY", ""),
        model=pick("PULSE_VISION_MODEL", RECOMMENDED_VISION_MODEL),
        api_style=pick("PULSE_VISION_API_STYLE", "responses"),
        timeout_s=timeout,
        session=pick("PULSE_VISION_SESSION", "pulse-media-library"),
        max_output_tokens=max_tokens,
        caption_max_tokens=caption_tokens,
        video_frames=video_frames,
        video_frame_width=frame_width,
    )


def _mime_of(file_name: str) -> str:
    suffix = Path(file_name).suffix.lower()
    return {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".bmp": "image/bmp",
        ".gif": "image/gif",
    }.get(suffix, "image/jpeg")


def image_for_vision(data: bytes, file_name: str) -> tuple[bytes, str]:
    """把素材转成视觉接口能吃的栅格图。

    Photoshop 文档（``.psd`` / ``.psb``）不是栅格格式，模型接口不认，所以先解出
    合并图再编码成 PNG；其它格式原样送。转换只做解码与必要的降采样，不裁剪、不调色。
    """
    if is_psd(data) or is_psd_name(file_name):
        return psd_to_png(data, max_side=PSD_MAX_SIDE), "image/png"
    return data, _mime_of(file_name)


def _to_chat_content(content: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把统一的 content 片段转成 Chat Completions 形态。"""
    converted: list[dict[str, Any]] = []
    for part in content:
        if part.get("type") == "input_text":
            converted.append({"type": "text", "text": part.get("text", "")})
        elif part.get("type") == "input_image":
            converted.append({"type": "image_url", "image_url": {"url": part.get("image_url", "")}})
    return converted


def post_json(
    config: VisionConfig, payload: dict[str, Any], *, client: Any | None = None
) -> dict[str, Any]:
    """把 payload POST 到配置的端点并返回 JSON；失败统一抛 ``VisionAPIError``。

    视觉识别与短文生成共用这条通道，避免两处各写一份请求与报错逻辑。

   """
    last_error: Exception | None = None
    for attempt in range(RETRY_ATTEMPTS):
        final = attempt + 1 >= RETRY_ATTEMPTS
        try:
            response = _post_once(config, payload, client=client)
        except Exception as exc:  # noqa: BLE001 - 需要区分网络类异常再决定是否重试
            if not _is_transient_exception(exc) or final:
                raise
            last_error = exc
        else:
            if 200 <= response.status_code < 300:
                return response.json()
            if response.status_code not in RETRYABLE_STATUS or final:
                provider_type, provider_message = _provider_error_of(response)
                hint = _hint_for(response.status_code, provider_type, provider_message)
                if 300 <= response.status_code < 400:
                    # 把 3xx 当成功会拿到一份"看起来是 JSON 的错误页"，这里显式点明配置问题
                    location = (getattr(response, "headers", {}) or {}).get("location", "")
                    hint = (
                        "接口返回重定向（3xx）而不是结果，可能是 base_url 少了/多了路径，"
                        f"或网关要求登录（Location: {location}）"
                    )
                raise VisionAPIError(
                    response.status_code,
                    provider_type,
                    provider_message,
                    hint,
                )
            last_error = VisionAPIError(response.status_code)
        time.sleep(RETRY_BACKOFF_S)
    raise VisionAPIError(0, "Unknown", str(last_error or "未知错误"), "已重试仍失败")


def _post_once(config: VisionConfig, payload: dict[str, Any], *, client: Any | None):
    """真正发一次请求（不含重试）。"""
    import httpx  # 项目依赖，按需导入避免无网络环境下的额外开销

    headers = {
        "Authorization": f"Bearer {config.api_key}",
        "Content-Type": "application/json",
        # OpenCode Go 强制要求：缺这个头会直接返回 400 MissingSessionID
        "x-opencode-session": config.session or "pulse-media-library",
    }
    url = config.endpoint
    if client is not None:
        return client.post(url, headers=headers, json=payload)
    with httpx.Client(timeout=config.timeout_s) as http_client:
        return http_client.post(url, headers=headers, json=payload)


def _is_transient_exception(exc: Exception) -> bool:
    """网络超时 / 连接中断 / 5xx 网关错误才值得重试。"""
    import httpx

    if isinstance(exc, httpx.TransportError):  # 含 TimeoutException / ConnectError
        return True
    return isinstance(exc, VisionAPIError) and exc.status in RETRYABLE_STATUS


class VisionDescriber:
    """调用多模态模型生成描述（支持 Responses API 与 Chat Completions）。"""

    def __init__(
        self,
        config: VisionConfig,
        *,
        client: Any | None = None,
        catalog: CategoryCatalog | None = None,
    ) -> None:
        self.config = config
        self._client = client
        #: 既有品类清单：让模型从库里真实存在的品类中选，而不是自己编
        self.catalog = catalog or CategoryCatalog()
        #: 最近一次调用的 token 用量（含重试后的那次），供控制台显示成本
        self.last_usage: dict[str, Any] = {}

    def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        return post_json(self.config, payload, client=self._client)

    def _build_payload(self, data_url: str, *, file_name: str, process: str, sub_process: str):
        prompt = (
            f"品类：{process}/{sub_process}；源文件：{file_name}。请按系统提示输出 JSON。"
        )
        content = [
            {"type": "input_text", "text": prompt},
            {"type": "input_image", "image_url": data_url},
        ]
        return self._compose_payload(content, video=False)

    def _build_frames_payload(
        self,
        frames: list[bytes],
        *,
        file_name: str,
        process: str,
        sub_process: str,
        duration_s: float = 0.0,
        size_text: str = "",
    ) -> dict[str, Any]:
        """把一段视频抽出的多张静帧拼成一次多图请求。"""
        head = f"以下 {len(frames)} 张画面来自同一段视频，按时间顺序抽出"
        if duration_s > 0:
            head += f"（时长约 {duration_s:.1f} 秒）"
        if size_text:
            head += f"（原始分辨率 {size_text}）"
        prompt = (
            head
            + f"。品类：{process}/{sub_process}；源文件：{file_name}。请按系统提示输出 JSON。"
        )
        content: list[dict[str, Any]] = [{"type": "input_text", "text": prompt}]
        for frame in frames:
            encoded = base64.b64encode(frame).decode("ascii")
            content.append(
                {"type": "input_image", "image_url": f"data:image/jpeg;base64,{encoded}"}
            )
        return self._compose_payload(content, video=True)

    def _compose_payload(self, content: list[dict[str, Any]], *, video: bool) -> dict[str, Any]:
        """把统一的 content 片段拼成对应 API 形态的载荷。"""
        limit = self.config.max_output_tokens
        instructions = build_system_prompt(self.catalog, video=video)
        if self.config.api_style == "responses":
            payload: dict[str, Any] = {
                "model": self.config.model,
                "instructions": instructions,
                "input": [{"role": "user", "content": content}],
            }
            if limit > 0:
                payload["max_output_tokens"] = limit
            return payload
        payload = {
            "model": self.config.model,
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": instructions},
                {"role": "user", "content": _to_chat_content(content)},
            ],
        }
        if limit > 0:
            payload["max_tokens"] = limit
        return payload

    @staticmethod
    def _extract_text(body: dict[str, Any], api_style: str) -> str:
        """从两种 API 形态的响应里取出模型文本。"""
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

    def describe(
        self, data: bytes, *, file_name: str, process: str, sub_process: str
    ) -> Description:
        if not model_supports_images(self.config, client=self._client):
            raise TextOnlyModelError(
                f"模型 {self.config.model} 不能识图（只有文本能力，或需在中国区单独开通）。"
                f"请改用 {RECOMMENDED_VISION_MODEL}（备选 {FALLBACK_VISION_MODEL}）。"
            )
        # PSD / PSB 先解成 PNG 再送：模型接口不认 Photoshop 文档（见 image_for_vision）
        payload_bytes, mime = image_for_vision(data, file_name)
        encoded = base64.b64encode(payload_bytes).decode("ascii")
        payload = self._build_payload(
            f"data:{mime};base64,{encoded}",
            file_name=file_name,
            process=process,
            sub_process=sub_process,
        )
        # 思考把预算吃光时会自动放大预算重试，而不是直接退回基础描述
        body = self._post_with_budget_retry(payload)
        parsed = _loads_json_object(self._extract_text(body, self.config.api_style))
        return self._finish(parsed, process=process, sub_process=sub_process)

    def describe_frames(
        self,
        frames: list[bytes],
        *,
        file_name: str,
        process: str,
        sub_process: str,
        duration_s: float = 0.0,
        size_text: str = "",
    ) -> Description:
        """把同一段视频抽出的多张静帧当"一段连续画面"来写描述。

        接口不支持视频输入（实测 `input_video` 被拒），所以走抽帧 + 多图这条路。
        """
        if not model_supports_images(self.config, client=self._client):
            raise TextOnlyModelError(
                f"模型 {self.config.model} 不能识图（只有文本能力，或需在中国区单独开通）。"
                f"请改用 {RECOMMENDED_VISION_MODEL}（备选 {FALLBACK_VISION_MODEL}）。"
            )
        if not frames:
            raise ValueError("没有可识别的视频帧")
        payload = self._build_frames_payload(
            frames,
            file_name=file_name,
            process=process,
            sub_process=sub_process,
            duration_s=duration_s,
            size_text=size_text,
        )
        body = self._post_with_budget_retry(payload)
        parsed = _loads_json_object(self._extract_text(body, self.config.api_style))
        return self._finish(parsed, process=process, sub_process=sub_process)

    def _post_with_budget_retry(self, payload: dict[str, Any]) -> dict[str, Any]:
        """发请求；若输出被思考吃光就放大预算重试一次。"""
        body = self._post(payload)
        self.last_usage = dict(body.get("usage") or {})
        try:
            check_response_complete(body)
        except OutputTruncatedError:
            # Responses 用 max_output_tokens，chat 用 max_tokens——写错字段等于没放大预算
            field = (
                "max_output_tokens"
                if self.config.api_style == "responses"
                else "max_tokens"
            )
            limit = int(
                payload.get(field)
                or payload.get("max_output_tokens")
                or self.config.max_output_tokens
                or 0
            )
            retry_payload = {**payload, field: escalated_budget(limit)}
            body = self._post(retry_payload)
            self.last_usage = dict(body.get("usage") or {})
            check_response_complete(body)
        return body

    def usage_text(self) -> str:
        """把 token 用量说成人话（含思考 token）。"""
        usage = self.last_usage or {}
        if not usage:
            return ""
        details = usage.get("output_tokens_details") or {}
        parts = [
            f"输入 {usage.get('input_tokens', 0)}",
            f"输出 {usage.get('output_tokens', 0)}",
        ]
        if details.get("reasoning_tokens"):
            parts.append(f"其中思考 {details['reasoning_tokens']}")
        if usage.get("total_tokens"):
            parts.append(f"合计 {usage['total_tokens']}")
        return " token，".join(parts) + " token"

    def _finish(self, parsed: dict[str, Any], *, process: str, sub_process: str) -> Description:
        """两种入口（单图 / 视频多帧）共用的解析与校验。"""
        summary = str(parsed.get("summary") or "").strip()
        details = str(parsed.get("details") or "").strip()
        raw_keywords = parsed.get("keywords") or []
        if isinstance(raw_keywords, str):
            # 模型偶尔把数组写成逗号分隔的一行；按字符迭代会得到单个汉字
            raw_keywords = re.split(r"[,，、;；\s]+", raw_keywords)
        elif not isinstance(raw_keywords, (list, tuple)):
            raw_keywords = []
        keywords = tuple(str(item).strip() for item in raw_keywords if str(item).strip())
        if not summary and not details:
            raise ValueError("视觉模型返回内容为空")
        # 品类：优先采信模型的判断，但必须是既有品类；否则用关键词兜底
        resolved_process, resolved_sub, category_source = resolve_category(
            str(parsed.get("process") or ""),
            str(parsed.get("sub_process") or ""),
            text=f"{summary} {details}",
            keywords=keywords,
            catalog=self.catalog,
        )
        if category_source == "none" and self.catalog.has(process, sub_process):
            # 模型没判断出来：保留调用方（页面下拉框/人工）已经选好的品类
            resolved_process, resolved_sub, category_source = process, sub_process, "manual"

        # 复核标记：只认画面里看得见的三样东西；模型没给就当一个都没标
        review_flags = normalize_keys(parsed)
        flags_reported = any(field_name in parsed for field_name in MODEL_FLAG_FIELDS)

        suspicious = find_unverified_claims(f"{summary} {details}")
        warnings: list[str] = []
        if suspicious:
            warnings.append(
                "描述里出现数字/规格类表述（" + "、".join(suspicious) + "）："
                "若来自图中铭牌或标牌则可用，否则请删掉后再入库。"
            )
        if not flags_reported:
            warnings.append(
                "模型没返回复核标记（他人商标/客户文件/防护缺失）：入库前请人工看一眼画面。"
            )
        if self.catalog and category_source == "none":
            warnings.append("没能判断出品类，请在上方手动选择后再入库。")
        return Description(
            summary=summary or details[:40],
            details=details or summary,
            keywords=keywords,
            source="vision",
            warnings=tuple(warnings),
            process=resolved_process,
            sub_process=resolved_sub,
            category_source=category_source,
            review_flags=review_flags,
        )


def build_describer(
    root: Path | None = None,
    *,
    client: Any | None = None,
    catalog: CategoryCatalog | None = None,
    config: VisionConfig | None = None,
) -> Callable[..., Description]:
    """返回可用描述器：优先视觉模型，未配置时退化为基础信息描述。"""
    resolved = config or vision_config_from_env(root)
    if resolved.enabled:
        return VisionDescriber(resolved, client=client, catalog=catalog).describe

    def _fallback(
        data: bytes, *, file_name: str, process: str, sub_process: str
    ) -> Description:
        return heuristic_describe(
            data, file_name=file_name, process=process, sub_process=sub_process
        )

    return _fallback


def _loads_json_object(text: str) -> dict[str, Any]:
    """容错解析模型输出的 JSON（允许 ```json 代码块与前后散文）。"""
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    preview = cleaned[:200]
    parsed: Any = None
    parsed_ok = False
    try:
        parsed = json.loads(cleaned)
        parsed_ok = True
    except json.JSONDecodeError:
        parsed_ok = False
    if parsed_ok:
        if not isinstance(parsed, dict):
            # 模型返回 null / 数组时不能包成 {"summary": "None"} 混入库
            raise ValueError(
                f"视觉模型返回的不是 JSON 对象（{type(parsed).__name__}）：{preview!r}"
            )
        return parsed
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start >= 0 and end > start:
        try:
            parsed = json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError as exc:
            raise ValueError(f"视觉模型返回内容不是 JSON（{exc.msg}）：{preview!r}") from exc
        if isinstance(parsed, dict):
            return parsed
        raise ValueError(
            f"视觉模型返回的不是 JSON 对象（{type(parsed).__name__}）：{preview!r}"
        )
    # 把原文带出来：被 max_output_tokens 截断时，只看"不是 JSON"根本没法排查
    raise ValueError(f"视觉模型返回内容不是 JSON（可能被输出上限截断）：{preview!r}")


def probe_png(width: int = 8, height: int = 8) -> bytes:
    """生成一张纯色探针图（标准库实现，用于视觉模型自检）。"""
    import zlib

    raw = b"".join(b"\x00" + b"\xff\x00\x00" * width for _ in range(height))

    def chunk(tag: bytes, payload: bytes) -> bytes:
        body = tag + payload
        return (
            struct.pack(">I", len(payload))
            + body
            + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def probe_vision(config: VisionConfig, *, client: Any | None = None) -> dict[str, Any]:
    """自检：验证地址、密钥与模型是否真的能识图。

    返回 ``{"ok": bool, "stage": str, "message": str, ...}``，供命令行与页面提示使用。
    """
    if not config.enabled:
        return {
            "ok": False,
            "stage": "config",
            "message": "未配置 PULSE_VISION_API_KEY，无法调用视觉模型。",
        }
    if not model_supports_images(config, client=client):
        modalities = provider_model_modalities(config, client=client)
        image_models = provider_image_models(config, client=client)
        if modalities is not None:
            detail = f"（供应商声明的输入模态：{'、'.join(modalities)}）"
        elif image_models is None:
            detail = (
                "（供应商能力查询失败，可能是网络或密钥临时问题；"
                "60 秒后重试自检即可，本地名单把该模型判为纯文本）"
            )
        else:
            detail = "（供应商未提供 input_modalities，按本地名单判断）"
        if image_models:
            advice = f"请改用该端点声明可识图的模型：{'、'.join(image_models[:3])}"
        else:
            advice = f"请改用 {RECOMMENDED_VISION_MODEL}（备选 {FALLBACK_VISION_MODEL}）"
        return {
            "ok": False,
            "stage": "model",
            "message": (
                f"模型 {config.model} 不能识图{detail}；"
                f"{advice}，或改用支持图片输入的同名模型所在的服务端点。"
            ),
            "model": config.model,
            "endpoint": config.endpoint,
        }
    try:
        description = VisionDescriber(config, client=client).describe(
            probe_png(), file_name="probe.png", process="自检", sub_process="探针"
        )
    except Exception as exc:  # noqa: BLE001 - 自检需要把任何失败原因回报给用户
        result: dict[str, Any] = {
            "ok": False,
            "stage": "request",
            "message": str(exc),
            "endpoint": config.endpoint,
            "model": config.model,
            "session": config.session,
        }
        if isinstance(exc, VisionAPIError):
            result["status"] = exc.status
            result["provider_type"] = exc.provider_type
            result["hint"] = exc.hint
        return result
    return {
        "ok": True,
        "stage": "done",
        "message": "视觉模型可用。",
        "endpoint": config.endpoint,
        "model": config.model,
        "session": config.session,
        "summary": description.summary,
        "warnings": list(description.warnings),
    }
