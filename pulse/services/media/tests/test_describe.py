"""素材描述自动生成测试：图片信息解析、兜底描述、视觉模型、参数防编造。"""

from __future__ import annotations

import json
import struct
from datetime import datetime

import httpx
import pytest

from pulse.services.media.describe import (
    SYSTEM_PROMPT,
    TextOnlyModelError,
    RETRYABLE_STATUS,
    OutputTruncatedError,
    VisionAPIError,
    VisionConfig,
    VisionDescriber,
    billing_issue_reason,
    build_system_prompt,
    build_describer,
    find_unverified_claims,
    heuristic_describe,
    model_supports_images,
    parse_capture_time,
    probe_png,
    probe_image,
    probe_vision,
    provider_model_modalities,
    vision_config_from_env,
    vision_model_supports_images,
)
from pulse.services.media.categories import Category, CategoryCatalog
from pulse.services.media import describe as describe_module


def _png(width: int, height: int) -> bytes:
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + struct.pack(">II", width, height)
        + b"\x08\x02\x00\x00\x00"
    )


def _jpeg(width: int, height: int) -> bytes:
    sof = b"\xff\xc0" + struct.pack(">H", 17) + b"\x08" + struct.pack(">HH", height, width)
    return b"\xff\xd8" + b"\xff\xe0" + struct.pack(">H", 4) + b"\x00\x00" + sof + b"\xff\xd9"


def test_probe_image_reads_png_and_jpeg_sizes() -> None:
    png = probe_image(_png(4032, 3024))
    assert (png.fmt, png.width, png.height) == ("png", 4032, 3024)
    assert png.orientation == "横向构图"
    assert png.size_text == "4032×3024 横向构图"
    jpeg = probe_image(_jpeg(1080, 1920))
    assert (jpeg.fmt, jpeg.width, jpeg.height) == ("jpeg", 1080, 1920)
    assert jpeg.orientation == "竖向构图"


def test_probe_unknown_format_is_tolerated() -> None:
    info = probe_image(b"not-an-image")
    assert info.fmt == "unknown"
    assert info.size_text == "分辨率未知"


def test_parse_capture_time_from_common_names() -> None:
    assert parse_capture_time("IMG_20250914_091930.jpg") == datetime(2025, 9, 14)
    assert parse_capture_time("mmexport1654645028396.jpg") is not None
    assert parse_capture_time("无时间文件名.jpg") is None


def test_heuristic_description_uses_only_visible_facts() -> None:
    description = heuristic_describe(
        _png(800, 600), file_name="IMG_20250914_091930.png", process="加工件", sub_process="机床件"
    )
    assert description.source == "heuristic"
    assert "加工件-机床件" in description.summary
    assert "800×600" in description.summary
    assert "2025-09-14" in description.details
    assert "加工件" in description.keywords
    assert description.warnings
    # 兜底描述不得编造材质 / 公差 / 产能等画面不可见参数
    assert find_unverified_claims(description.details) == ()


def test_find_unverified_claims_flags_specs() -> None:
    text = "可见 HT300 材质，单重 2.5 吨，公差 ±0.05mm，月产能 300 件。"
    hits = find_unverified_claims(text)
    assert any("HT300" in item for item in hits)
    assert any("吨" in item for item in hits)
    assert any("公差" in item for item in hits)
    assert any("月产" in item for item in hits)


def test_vision_describer_parses_json_and_warns_on_specs() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["payload"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "summary": "多件灰色机床床身铸件整齐堆放",
                                    "details": "画面为户外场地堆放的大型铸件，表面喷灰色底漆，材质 HT300。",
                                    "keywords": ["机床床身", "灰色底漆"],
                                },
                                ensure_ascii=False,
                            )
                        }
                    }
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    describer = VisionDescriber(
        VisionConfig(api_key="k", model="vision-test", api_style="chat"), client=client
    )
    description = describer.describe(
        _png(800, 600), file_name="IMG_1.png", process="铸件", sub_process="机床件"
    )
    assert description.source == "vision"
    assert description.keywords == ("机床床身", "灰色底漆")
    assert any("HT300" in item for item in description.warnings)
    payload = captured["payload"]
    assert payload["model"] == "vision-test"
    assert payload["messages"][0]["content"] == SYSTEM_PROMPT
    image_url = payload["messages"][1]["content"][1]["image_url"]["url"]
    assert image_url.startswith("data:image/png;base64,")


def test_vision_describer_rejects_empty_output() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"choices": [{"message": {"content": json.dumps({"summary": "", "details": ""})}}]}
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    describer = VisionDescriber(VisionConfig(api_key="k"), client=client)
    with pytest.raises(ValueError):
        describer.describe(b"x", file_name="a.png", process="铸件", sub_process="阀体")


def test_vision_describer_parses_review_flags() -> None:
    """模型多吐三个布尔字段，就地把它们收成复核标记（只提示，不影响入库）。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "summary": "工人在机床旁查看刚下线的床身铸件",
                                    "details": "画面右侧有员工侧脸，背景堆放着带外协厂铭牌的周转箱，砂轮护罩敞着。",
                                    "keywords": ["机床床身", "工人"],
                                    "has_safety_issue": True,
                                    "has_third_party_mark": "true",
                                    "has_customer_doc": False,
                                },
                                ensure_ascii=False,
                            )
                        }
                    }
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    describer = VisionDescriber(
        VisionConfig(api_key="k", api_style="chat"), client=client
    )

    description = describer.describe(
        _png(800, 600), file_name="IMG_2.png", process="铸件", sub_process="机床件"
    )

    assert description.review_flags == ("safety_issue", "third_party_mark")
    assert not any("复核标记" in item for item in description.warnings)


def test_vision_describer_warns_when_review_flags_are_absent() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {"summary": "灰色铸件堆场", "details": "户外堆放。", "keywords": ["铸件"]},
                                ensure_ascii=False,
                            )
                        }
                    }
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    describer = VisionDescriber(
        VisionConfig(api_key="k", api_style="chat"), client=client
    )

    description = describer.describe(
        _png(400, 300), file_name="IMG_3.png", process="铸件", sub_process="阀体"
    )

    assert description.review_flags == ()
    assert any("复核标记" in item for item in description.warnings)


def test_responses_style_payload_and_parsing() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["payload"] = json.loads(request.content)
        text = "```json\n" + json.dumps(
            {"summary": "阀体铸件整齐堆放", "details": "可见灰色阀体铸件。", "keywords": ["阀体"]},
            ensure_ascii=False,
        ) + "\n```"
        return httpx.Response(
            200,
            json={"output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}]},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    describer = VisionDescriber(
        VisionConfig(api_key="k", model="deepseek-v4-flash-vision-exp"), client=client
    )
    description = describer.describe(
        probe_png(), file_name="a.png", process="铸件", sub_process="阀体"
    )
    assert captured["url"] == "https://opencode.ai/zen/go/v1/responses"
    payload = captured["payload"]
    assert payload["model"] == "deepseek-v4-flash-vision-exp"
    assert payload["instructions"] == SYSTEM_PROMPT
    assert payload["input"][0]["content"][1]["type"] == "input_image"
    assert description.summary == "阀体铸件整齐堆放"
    assert description.keywords == ("阀体",)


def test_text_only_model_is_rejected() -> None:
    assert vision_model_supports_images("deepseek-v4-flash-vision-exp") is True
    assert vision_model_supports_images("deepseek-v4-flash") is False
    describer = VisionDescriber(VisionConfig(api_key="k", model="deepseek-v4-flash"))
    with pytest.raises(TextOnlyModelError) as excinfo:
        describer.describe(b"x", file_name="a.png", process="铸件", sub_process="阀体")
    assert "不能识图" in str(excinfo.value)


def test_probe_png_is_valid() -> None:
    info = probe_image(probe_png())
    assert (info.fmt, info.width, info.height) == ("png", 8, 8)


def test_probe_vision_reports_config_and_model_problems() -> None:
    assert probe_vision(VisionConfig())["stage"] == "config"
    wrong_model = probe_vision(VisionConfig(api_key="k", model="deepseek-v4-flash"))
    assert wrong_model["stage"] == "model"
    assert "deepseek-v4-flash-vision-exp" in wrong_model["message"]


def test_probe_vision_ok_with_mock_client() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": json.dumps(
                                    {"summary": "纯色探针图", "details": "红色方块。", "keywords": []},
                                    ensure_ascii=False,
                                ),
                            }
                        ],
                    }
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    result = probe_vision(VisionConfig(api_key="k"), client=client)
    assert result["ok"] is True
    assert result["stage"] == "done"
    assert result["endpoint"].endswith("/responses")


def test_vision_config_reads_env_file(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("PULSE_VISION_API_KEY", raising=False)
    (tmp_path / ".env").write_text(
        "PULSE_VISION_API_KEY=from-file\nPULSE_VISION_MODEL=my-model\n", encoding="utf-8"
    )
    config = vision_config_from_env(tmp_path)
    assert config.enabled is True
    assert config.api_key == "from-file"
    assert config.model == "my-model"


def test_build_describer_falls_back_without_key(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("PULSE_VISION_API_KEY", raising=False)
    describe = build_describer(tmp_path)
    description = describe(b"x", file_name="a.jpg", process="铸件", sub_process="阀体")
    assert description.source == "heuristic"


def test_request_carries_opencode_session_header() -> None:
    """OpenCode Go 缺 x-opencode-session 会直接 400，必须默认带上。"""
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["session"] = request.headers.get("x-opencode-session", "")
        captured["auth"] = request.headers.get("authorization", "")
        return httpx.Response(
            200,
            json={
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": json.dumps(
                                    {"summary": "灰色阀体铸件", "details": "可见灰色铸件。", "keywords": ["阀体"]},
                                    ensure_ascii=False,
                                ),
                            }
                        ],
                    }
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    VisionDescriber(VisionConfig(api_key="secret-key"), client=client).describe(
        probe_png(), file_name="a.png", process="铸件", sub_process="阀体"
    )
    assert captured["session"] == "pulse-media-library"
    assert captured["auth"] == "Bearer secret-key"


def test_api_error_surfaces_provider_message_and_hint() -> None:
    """服务端错误必须把原文带出来——只报 "400 Bad Request" 无法排障。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "type": "error",
                "error": {
                    "type": "MissingSessionID",
                    "message": "Request is missing x-opencode-session",
                },
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    describer = VisionDescriber(VisionConfig(api_key="k"), client=client)
    with pytest.raises(VisionAPIError) as excinfo:
        describer.describe(probe_png(), file_name="a.png", process="铸件", sub_process="阀体")
    message = str(excinfo.value)
    assert excinfo.value.status == 400
    assert excinfo.value.provider_type == "MissingSessionID"
    assert "x-opencode-session" in message
    assert "PULSE_VISION_SESSION" in message  # 带回中文处理建议


def test_403_subscription_lapsed_is_reported_as_billing_not_permission() -> None:
    """2026-10-16 真实故障：上游订阅失效时返回 403，但**不是**密钥权限问题。

    服务端原文是 "Your Go subscription ended because its payment method needs
    authorization"。如果只按状态码给建议，运营会跑去重配 Key（白折腾），
    所以这里必须直说"订阅/付款"，并把续订入口带出来。
    """
    upstream = (
        "Upstream request failed: Your Go subscription ended because its payment "
        "method needs authorization. Subscribe again at "
        "https://opencode.ai/console/wrk_01M24KKJW8YNJGYX4FXQFECHQV/go."
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403, json={"error": {"type": "server_error", "message": upstream}}
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(VisionAPIError) as excinfo:
        VisionDescriber(VisionConfig(api_key="k"), client=client).describe(
            probe_png(), file_name="a.png", process="铸件", sub_process="阀体"
        )

    message = str(excinfo.value)
    assert excinfo.value.status == 403
    assert "订阅" in message and "付款" in message
    assert "https://opencode.ai/console/wrk_01M24KKJW8YNJGYX4FXQFECHQV/go" in message
    assert "密钥无该模型的调用权限" not in message  # 不能把方向带偏


def test_403_without_billing_text_keeps_permission_hint() -> None:
    """普通 403（确实是没权限）仍给权限建议，别把两种情况搞混。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403, json={"error": {"type": "forbidden", "message": "model not enabled"}}
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(VisionAPIError) as excinfo:
        VisionDescriber(VisionConfig(api_key="k"), client=client).describe(
            probe_png(), file_name="a.png", process="铸件", sub_process="阀体"
        )

    assert "密钥无该模型的调用权限" in str(excinfo.value)


def test_billing_detection_helper_covers_common_wording() -> None:
    for text in (
        "Your Go subscription ended because its payment method needs authorization.",
        "Insufficient credit balance",
        "订阅已到期，请续订",
        "余额不足",
    ):
        assert billing_issue_reason(text), text
    assert billing_issue_reason("model not enabled") == ""
    assert billing_issue_reason("") == ""


def test_model_supports_images_asks_provider_when_name_list_says_no() -> None:
    """名称名单只是"某一家供应商的经验"：供应商说能识图就以供应商为准。

    2026-10-16 实测：DeepSeek 官方的 `deepseek-flash` 就是 V4.1-Flash，
    `input_modalities` 含 image；而 OpenCode Go 的同名模型是纯文本。
    只看名字会把前者误判，把整个素材库的上传挡死。
    """
    from pulse.services.media import describe as describe_module

    describe_module.MODEL_MODALITIES_CACHE_CLEAR()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/models")
        return httpx.Response(
            200,
            json={"data": [{"id": "deepseek-flash", "input_modalities": ["text", "image"]}]},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    config = VisionConfig(
        base_url="https://api.deepseek.com/v1", api_key="k", model="deepseek-flash"
    )

    assert vision_model_supports_images("deepseek-flash") is False  # 本地名单仍判否
    assert model_supports_images(config, client=client) is True    # 供应商说了算


def test_model_supports_images_falls_back_when_modalities_missing() -> None:
    from pulse.services.media import describe as describe_module

    describe_module.MODEL_MODALITIES_CACHE_CLEAR()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"id": "deepseek-flash"}]})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    config = VisionConfig(
        base_url="https://api.deepseek.com/v1", api_key="k", model="deepseek-flash"
    )

    assert model_supports_images(config, client=client) is False
    assert provider_model_modalities(config, client=client) is None


def test_model_modalities_result_is_cached() -> None:
    from pulse.services.media import describe as describe_module

    describe_module.MODEL_MODALITIES_CACHE_CLEAR()
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(
            200, json={"data": [{"id": "deepseek-flash", "input_modalities": ["text", "image"]}]}
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    # 用本地名单判否的模型名，才会走到"问供应商"这条路径
    config = VisionConfig(
        base_url="https://example.test/v1", api_key="k", model="deepseek-flash"
    )

    assert model_supports_images(config, client=client) is True
    assert model_supports_images(config, client=client) is True
    assert len(calls) == 1, "能力查询必须缓存，否则每张图都多打一次网络"


def test_failed_modality_lookup_is_retried_after_short_ttl(monkeypatch) -> None:
    """查不到能力时不能永久缓存：启动时一次网络抖动会把整个进程钉在"不能识图"。"""
    from pulse.services.media import describe as describe_module

    describe_module.MODEL_MODALITIES_CACHE_CLEAR()
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("network down")
        return httpx.Response(
            200, json={"data": [{"id": "deepseek-flash", "input_modalities": ["text", "image"]}]}
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    config = VisionConfig(
        base_url="https://example.test/v1", api_key="k", model="deepseek-flash"
    )

    assert model_supports_images(config, client=client) is False
    assert model_supports_images(config, client=client) is False, "失败结果短期内仍缓存"
    assert len(calls) == 1

    # 模拟 60 秒后：把缓存过期时间调到过去，下一次查询应重试并成功
    key = ("https://example.test/v1", "deepseek-flash")
    describe_module._MODEL_MODALITIES_CACHE[key] = (None, 0.0)
    assert model_supports_images(config, client=client) is True
    assert len(calls) == 2


def test_probe_recommends_models_this_endpoint_actually_declares() -> None:
    """推荐语不能拍脑袋：端点没有的模型推荐了也没用（2026-11-25 用户实测踩坑）。"""
    from pulse.services.media import describe as describe_module

    describe_module.MODEL_MODALITIES_CACHE_CLEAR()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "qwen-vl-max", "input_modalities": ["text", "image"]},
                        {"id": "deepseek-flash", "input_modalities": ["text"]},
                    ]
                },
            )
        return httpx.Response(500, json={"error": {"message": "不应走到这里"}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    result = probe_vision(
        VisionConfig(base_url="https://example.test/v1", api_key="k", model="deepseek-flash"),
        client=client,
    )
    assert result["ok"] is False
    assert "qwen-vl-max" in result["message"]
    assert "deepseek-v4.1-flash" not in result["message"]


def test_probe_says_network_failure_instead_of_text_only() -> None:
    from pulse.services.media import describe as describe_module

    describe_module.MODEL_MODALITIES_CACHE_CLEAR()

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("network down")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    result = probe_vision(
        VisionConfig(base_url="https://example.test/v1", api_key="k", model="deepseek-flash"),
        client=client,
    )
    assert result["ok"] is False
    assert "查询失败" in result["message"]
    assert "60 秒后重试" in result["message"]


def test_probe_reports_provider_modalities_when_model_is_text_only() -> None:
    from pulse.services.media import describe as describe_module

    describe_module.MODEL_MODALITIES_CACHE_CLEAR()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200, json={"data": [{"id": "deepseek-v4-pro", "input_modalities": ["text"]}]}
            )
        return httpx.Response(500, json={"error": {"message": "不应走到这里"}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    result = probe_vision(
        VisionConfig(base_url="https://example.test/v1", api_key="k", model="deepseek-v4-pro"),
        client=client,
    )

    assert result["ok"] is False
    assert result["stage"] == "model"
    assert "text" in result["message"]  # 把供应商声明的模态写进原因


def test_api_error_handles_non_json_body() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, content=b"<html>bad gateway</html>")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(VisionAPIError) as excinfo:
        VisionDescriber(VisionConfig(api_key="k"), client=client).describe(
            probe_png(), file_name="a.png", process="铸件", sub_process="阀体"
        )
    assert excinfo.value.status == 502
    assert "bad gateway" in str(excinfo.value)


def test_probe_vision_reports_session_and_model_on_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={
                "type": "error",
                "error": {"type": "RegionError", "message": "only available hosted in China"},
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    result = probe_vision(VisionConfig(api_key="k"), client=client)
    assert result["ok"] is False
    assert result["stage"] == "request"
    assert result["status"] == 403
    assert result["session"] == "pulse-media-library"
    assert "deepseek-v4.1-flash" in result["hint"]


def test_recommended_model_can_read_images() -> None:
    assert vision_model_supports_images("deepseek-v4.1-flash") is True
    assert vision_model_supports_images("deepseek-v4-flash-vision-exp") is True
    assert VisionConfig().model == "deepseek-v4.1-flash"
    # 中文提示要同时给出推荐与备选
    describer = VisionDescriber(VisionConfig(api_key="k", model="deepseek-v4-pro"))
    with pytest.raises(TextOnlyModelError) as excinfo:
        describer.describe(b"x", file_name="a.png", process="铸件", sub_process="阀体")
    assert "deepseek-v4.1-flash" in str(excinfo.value)
    assert "deepseek-v4-flash-vision-exp" in str(excinfo.value)


def test_vision_config_reads_session_and_token_budget(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("PULSE_VISION_API_KEY", raising=False)
    (tmp_path / ".env").write_text(
        "PULSE_VISION_API_KEY=k\nPULSE_VISION_SESSION=my-session\n"
        "PULSE_VISION_MAX_TOKENS=800\n",
        encoding="utf-8",
    )
    config = vision_config_from_env(tmp_path)
    assert config.session == "my-session"
    assert config.max_output_tokens == 800


# ---------- 品类判定 ----------


def _catalog() -> CategoryCatalog:
    return CategoryCatalog(
        entries=(
            Category("铸件", "阀体", 103),
            Category("铸件", "箱体_支座", 90),
            Category("加工件", "机床件", 16),
            Category("人员", "", 6),
        )
    )


def test_system_prompt_without_catalog_is_unchanged() -> None:
    assert build_system_prompt(None) == SYSTEM_PROMPT
    assert build_system_prompt(CategoryCatalog()) == SYSTEM_PROMPT


def test_system_prompt_lists_allowed_categories() -> None:
    prompt = build_system_prompt(_catalog())
    assert prompt.startswith(SYSTEM_PROMPT)
    assert "铸件/阀体" in prompt and "人员" in prompt
    assert "只能从" in prompt, "必须明确要求模型从既有品类里选"


def _respond(payload_json: dict) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": json.dumps(payload_json, ensure_ascii=False),
                            }
                        ],
                    }
                ]
            },
        )

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_vision_category_is_used_when_valid() -> None:
    client = _respond(
        {
            "summary": "灰色阀体铸件堆放",
            "details": "画面可见多件灰色阀体铸件。",
            "keywords": ["阀体"],
            "process": "铸件",
            "sub_process": "箱体_支座",
        }
    )
    description = VisionDescriber(
        VisionConfig(api_key="k"), client=client, catalog=_catalog()
    ).describe(probe_png(), file_name="a.png", process="", sub_process="")
    assert (description.process, description.sub_process) == ("铸件", "箱体_支座")
    assert description.category_source == "vision"


def test_vision_category_falls_back_to_keywords_when_invalid() -> None:
    client = _respond(
        {
            "summary": "车间里一台机床正在加工工件",
            "details": "画面为机床加工工件的场景，可见铁屑与工装。",
            "keywords": ["机床", "加工"],
            "process": "自创品类",
            "sub_process": "自创子类",
        }
    )
    description = VisionDescriber(
        VisionConfig(api_key="k"), client=client, catalog=_catalog()
    ).describe(probe_png(), file_name="a.png", process="", sub_process="")
    assert (description.process, description.sub_process) == ("加工件", "机床件")
    assert description.category_source == "keyword"


def test_vision_category_unresolved_warns_and_asks_for_manual_pick() -> None:
    client = _respond(
        {
            "summary": "一只猫趴在键盘上",
            "details": "画面里只有一只猫，没有工业品。",
            "keywords": ["猫"],
            "process": "",
            "sub_process": "",
        }
    )
    description = VisionDescriber(
        VisionConfig(api_key="k"), client=client, catalog=_catalog()
    ).describe(probe_png(), file_name="a.png", process="", sub_process="")
    assert (description.process, description.sub_process) == ("", "")
    assert description.category_source == "none"
    assert any("手动选择" in item for item in description.warnings)


def test_hint_category_kept_when_model_cannot_tell() -> None:
    """模型判断不出来时，保留调用方（页面下拉框）已经选好的品类。"""
    client = _respond(
        {
            "summary": "一只猫趴在键盘上",
            "details": "画面里只有一只猫，没有工业品。",
            "keywords": ["猫"],
            "process": "",
            "sub_process": "",
        }
    )
    description = VisionDescriber(
        VisionConfig(api_key="k"), client=client, catalog=_catalog()
    ).describe(probe_png(), file_name="a.png", process="铸件", sub_process="阀体")
    assert (description.process, description.sub_process) == ("铸件", "阀体")
    assert description.category_source == "manual"


def test_prompt_asks_for_category_when_catalog_present() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["payload"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": json.dumps(
                                    {
                                        "summary": "x",
                                        "details": "y",
                                        "keywords": [],
                                        "process": "人员",
                                        "sub_process": "",
                                    },
                                    ensure_ascii=False,
                                ),
                            }
                        ],
                    }
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    description = VisionDescriber(
        VisionConfig(api_key="k"), client=client, catalog=_catalog()
    ).describe(probe_png(), file_name="a.png", process="", sub_process="")
    instructions = captured["payload"]["instructions"]
    assert "铸件/阀体" in instructions and "人员" in instructions
    # 无子类的品类也要能落库
    assert (description.process, description.sub_process) == ("人员", "")


# ---------- 网络抖动重试 ----------


def _ok_body() -> dict:
    return {
        "output": [
            {
                "type": "message",
                "content": [
                    {
                        "type": "output_text",
                        "text": json.dumps(
                            {"summary": "阀体铸件", "details": "可见灰色阀体。", "keywords": ["阀体"]},
                            ensure_ascii=False,
                        ),
                    }
                ],
            }
        ]
    }


def test_transport_error_is_retried_once(monkeypatch) -> None:
    """网络超时/中断重试一次：实测"大图超时"会让识别直接退回、进而入不了库。"""
    monkeypatch.setattr(describe_module, "RETRY_BACKOFF_S", 0)
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectTimeout("第一次连接超时")
        return httpx.Response(200, json=_ok_body())

    client = httpx.Client(transport=httpx.MockTransport(handler))
    description = VisionDescriber(VisionConfig(api_key="k"), client=client).describe(
        probe_png(), file_name="a.png", process="铸件", sub_process="阀体"
    )
    assert description.source == "vision"
    assert len(calls) == 2, "应当重试一次后成功"


def test_gateway_error_is_retried_then_reported(monkeypatch) -> None:
    monkeypatch.setattr(describe_module, "RETRY_BACKOFF_S", 0)
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(503, json={"error": {"type": "Unavailable", "message": "down"}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(VisionAPIError) as excinfo:
        VisionDescriber(VisionConfig(api_key="k"), client=client).describe(
            probe_png(), file_name="a.png", process="铸件", sub_process="阀体"
        )
    assert excinfo.value.status == 503
    assert len(calls) == 2, "5xx 要重试，但重试完仍失败就如实报错"


def test_auth_error_is_not_retried(monkeypatch) -> None:
    """Key 错了重试也没用，不该浪费时间。"""
    monkeypatch.setattr(describe_module, "RETRY_BACKOFF_S", 0)
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(401, json={"error": {"type": "AuthError", "message": "bad key"}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(VisionAPIError) as excinfo:
        VisionDescriber(VisionConfig(api_key="k"), client=client).describe(
            probe_png(), file_name="a.png", process="铸件", sub_process="阀体"
        )
    assert excinfo.value.status == 401
    assert len(calls) == 1
    assert 401 not in RETRYABLE_STATUS


def test_default_timeout_is_generous_for_large_photos() -> None:
    """默认超时不能按小图设：11MB 实拍图实测就要 13 秒。"""
    assert VisionConfig().timeout_s >= 60


# ---------- 输出预算被思考吃光（撞 max_output_tokens） ----------


def test_incomplete_response_raises_output_truncated() -> None:
    body = {
        "status": "incomplete",
        "incomplete_details": {"reason": "max_output_tokens"},
        "usage": {"output_tokens": 4000, "output_tokens_details": {"reasoning_tokens": 4000}},
        "output": [{"type": "reasoning", "content": [{"type": "reasoning_text", "text": "..."}]}],
    }
    with pytest.raises(OutputTruncatedError) as excinfo:
        describe_module.check_response_complete(body)
    assert "截断" in str(excinfo.value)
    assert "4000" in str(excinfo.value), "要把实际用量带出来，便于判断该调多大"


def test_escalated_budget_math() -> None:
    assert describe_module.escalated_budget(2000) == 6000
    assert describe_module.escalated_budget(4000) == 12000
    assert describe_module.escalated_budget(0) == 8000, "没配上限时给个安全值"
    assert describe_module.escalated_budget(8000) == 16000, "有天花板，别真发一个天价预算"
    # 配置本身已超过天花板时不能缩水——缩水后的重试必然再次截断，纯浪费调用
    assert describe_module.escalated_budget(100000) == 100000


def test_describe_retries_with_bigger_budget_when_truncated() -> None:
    """思考吃光预算时不能直接放弃——放大预算重试，这是"入不了库"的真凶之一。"""
    seen_max_tokens: list[int] = []
    truncated = {
        "status": "incomplete",
        "incomplete_details": {"reason": "max_output_tokens"},
        "usage": {"output_tokens": 4000, "output_tokens_details": {"reasoning_tokens": 4000}},
        "output": [{"type": "reasoning", "content": []}],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen_max_tokens.append(int(payload.get("max_output_tokens") or 0))
        if len(seen_max_tokens) == 1:
            return httpx.Response(200, json=truncated)
        return httpx.Response(200, json=_ok_body())

    client = httpx.Client(transport=httpx.MockTransport(handler))
    config = VisionConfig(api_key="k", max_output_tokens=2000)
    description = VisionDescriber(config, client=client).describe(
        probe_png(), file_name="a.png", process="铸件", sub_process="阀体"
    )
    assert description.source == "vision"
    assert seen_max_tokens == [2000, 6000], "第二次必须放大预算"


def test_describe_gives_up_if_still_truncated() -> None:
    truncated = {
        "status": "incomplete",
        "incomplete_details": {"reason": "max_output_tokens"},
        "usage": {"output_tokens": 12000, "output_tokens_details": {"reasoning_tokens": 12000}},
        "output": [{"type": "reasoning", "content": []}],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=truncated)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(OutputTruncatedError):
        VisionDescriber(VisionConfig(api_key="k"), client=client).describe(
            probe_png(), file_name="a.png", process="铸件", sub_process="阀体"
        )


def test_default_output_budget_leaves_headroom() -> None:
    """实测输出最多 1429 token；上限要留出足够冗余。"""
    assert VisionConfig().max_output_tokens >= 4000



# ---------------------------------------------------------------------------
# P2 回归：chat 截断、非对象 JSON、字符串关键词、3xx 不算成功、重试预算字段
# ---------------------------------------------------------------------------


def test_chat_finish_reason_length_is_treated_as_truncation() -> None:
    body = {
        "choices": [
            {"finish_reason": "length", "message": {"content": '{"summary": "机床'}}
        ],
        "usage": {
            "completion_tokens": 4000,
            "completion_tokens_details": {"reasoning_tokens": 3900},
        },
    }
    with pytest.raises(OutputTruncatedError) as excinfo:
        describe_module.check_response_complete(body)
    assert "4000" in str(excinfo.value)


def test_non_object_json_is_reported_instead_of_wrapped_as_none() -> None:
    with pytest.raises(ValueError, match="不是 JSON 对象"):
        describe_module._loads_json_object("null")
    with pytest.raises(ValueError, match="不是 JSON 对象"):
        describe_module._loads_json_object("[1, 2, 3]")


def test_chat_retry_escalates_max_tokens_not_max_output_tokens() -> None:
    payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        if len(payloads) == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"finish_reason": "length", "message": {"content": '{"summary": "机'}}
                    ],
                    "usage": {"completion_tokens": 4000},
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {
                                    "summary": "灰色机床床身铸件",
                                    "details": "机组旁堆放的床身铸件。",
                                    "keywords": ["机床床身"],
                                },
                                ensure_ascii=False,
                            )
                        },
                    }
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    describer = VisionDescriber(
        VisionConfig(api_key="k", model="vision-test", api_style="chat", max_output_tokens=2000),
        client=client,
    )
    description = describer.describe(
        _png(800, 600), file_name="IMG_2.png", process="铸件", sub_process="机床件"
    )

    assert description.summary == "灰色机床床身铸件"
    assert payloads[1]["max_tokens"] > payloads[0]["max_tokens"]
    assert "max_output_tokens" not in payloads[1]


def test_string_keywords_are_split_not_iterated_by_character() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "summary": "灰色阀体铸件",
                                    "details": "可见灰色阀体。",
                                    "keywords": "阀体、铸件, 灰色",
                                },
                                ensure_ascii=False,
                            )
                        }
                    }
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    describer = VisionDescriber(
        VisionConfig(api_key="k", model="vision-test", api_style="chat"), client=client
    )
    description = describer.describe(
        _png(400, 300), file_name="IMG_4.png", process="铸件", sub_process="阀体"
    )

    assert description.keywords == ("阀体", "铸件", "灰色")
    assert all(len(item) > 1 for item in description.keywords)


def test_redirect_is_not_treated_as_success() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302, headers={"location": "https://login.example.com/"}, content=b""
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    config = VisionConfig(api_key="k", model="vision-test", api_style="chat")
    with pytest.raises(VisionAPIError) as excinfo:
        describe_module.post_json(config, {"model": "vision-test"}, client=client)
    assert excinfo.value.status == 302
    assert "重定向" in (excinfo.value.hint or "")