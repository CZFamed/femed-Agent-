"""素材库图形化控制台（所有者：root）。

纯标准库实现（http.server + 内嵌 HTML），不引入任何新依赖：

- ``GET  /``             素材库页面（上传、容量预警、冷却状态）
- ``GET  /api/state``    素材清单 + 容量报告
- ``POST /api/assets``   上传实拍素材入库（图片/视频，multipart/form-data，需视觉识别凭据）
- ``POST /api/describe`` 选图后自动生成描述（摘要 / 细节 / 关键词），
  识别成功时同时签发"入库许可"凭据
- ``POST /api/usage``    标记素材已进入内容 / 发布（触发 15 天冷却）
- ``POST /api/recall``   按策略召回候选（新图优先 + 冷却过滤 + 加权随机）
- ``GET  /api/asset-image`` 素材预览（按 asset_id 回传图片/视频，支持 Range）
- ``GET  /api/asset-video`` 视频预览（HEVC 等浏览器放不了的编码先转码成 H.264）
- ``GET  /api/asset-thumb`` 缩略图（ffmpeg 生成 + 磁盘缓存，卡片 480px、预览 1600px）
- ``POST /api/caption``  按平台模式生成短文（报告 §3 的文案结构）

**入库许可（2026-09-11 新增）**：只有完成视觉识别的图片才允许入库。控制台上按钮在
识别成功前是灰色不可点的；服务端同样校验凭据，绕过页面直接调接口也进不来。
"""

from __future__ import annotations

_UNSET: object = object()  #: 区分「没传 last_used」和「传了 None」

#: 控制台单次 POST 的请求体上限。素材上传本身有 ``MAX_IMAGE_BYTES`` 把关，
#: 这里再加一道传输层闸门：没有上限时一个伪造的 Content-Length 就能把
#: 进程内存读空（``rfile.read(length)`` 会一直读到对方说停）。
MAX_POST_BYTES = 256 * 1024 * 1024

#: 拒绝请求时最多替客户端吞掉这么多字节，然后关连接。
#: 不读会让 socket 里留着未读数据就 close，Windows 直接发 RST，客户端拿不到 403/413。
_MAX_DRAIN_BYTES = 1024 * 1024

#: 拒绝请求时读 body 的最长等待时间（秒）：对方声明了巨大 Content-Length
#: 却几乎没发数据时，不能为了「读完」把请求线程挂住。
_DRAIN_TIMEOUT = 0.5

import hashlib
import glob
import json
import os
import re
import secrets
import threading
import tomllib
from dataclasses import replace
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from pulse import __version__
from pulse.api.http_server import ApiRouteMixin, ensure_local_bind
from pulse.services.media.catalog import MediaAsset, load_catalog, parse_front_matter
from pulse.services.media.categories import (
    CategoryCatalog,
    load_categories,
    resolve_category,
)
from pulse.services.media.config import (
    BRAND_NAME,
    REQUIRE_VISION_BEFORE_INGEST,
    SOURCE_TYPE_LABELS,
    SOURCE_TYPE_SELF_SHOT,
    VISION_TICKET_TTL_SECONDS,
    RecallConfig,
)
from pulse.services.media.describe import build_describer, heuristic_describe, read_env_file
from pulse.services.media.describe import VisionDescriber
from pulse.services.media.captions import (
    CAPTION_LANGUAGES,
    CAPTION_SPECS,
    caption_spec,
    generate_caption,
)
from pulse.services.media.describe import vision_config_from_env
from pulse.services.media.exporter import ExportEntry, export_entries
from pulse.services.media.video import extract_frames_from_bytes, is_video_name
from pulse.services.media.ingest import (
    DuplicateMediaError,
    LicenseDeclarationError,
    MediaIngestor,
    UnsupportedMediaError,
    description_details,
)
from pulse.services.media.ledger import RecallLedger
from pulse.services.media.psd import (
    DEFAULT_MAX_SIDE as PSD_PREVIEW_MAX_SIDE,
    PSD_SUFFIXES,
    UnsupportedPsdError,
    to_png as psd_to_png,
)
from pulse.services.media.policy import MediaCandidate, RecallPolicy
from pulse.services.media.thumbs import (
    DEFAULT_WIDTH as THUMB_DEFAULT_WIDTH,
    cache_root_for as thumb_cache_root_for,
    render_thumb,
)
from pulse.services.media.playback import (
    cache_root_for as playback_cache_root_for,
    ensure_playable,
    poster_frame,
)
from pulse.services.media.platforms import (
    RELAXED_LEVELS,
    level_label,
    platform_choices,
    platform_profile,
    prefer_media_kind,
    slot_pools,
    slot_score,
    top_tier,
    weakest_level,
)
from pulse.services.media.recall_rules import (
    RecallRuleStore,
    SlotRules,
    apply_profile,
    resolve_platform,
    rules_path_for,
)
from pulse.services.media.registry import DEFAULT_REGISTRY_NAME, MediaRegistry
from pulse.services.media.review import (
    REVIEW_HINTS,
    REVIEW_LABELS,
    REVIEW_SOURCE_MANUAL,
    REVIEW_SOURCE_NONE,
    REVIEW_SOURCE_VISION,
    PublishAuditLedger,
    PublishReviewGate,
)

PAGE_HTML = (
    "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'/>"
    "<meta name='viewport' content='width=device-width, initial-scale=1'/>"
    "<title>Pulse 素材库控制台</title><style>"
    "body{font-family:'Microsoft YaHei',system-ui,sans-serif;margin:0;background:#f5f6f8}"
    "header{background:#1f4e79;color:#fff;padding:18px 28px}"
    "header h1{margin:0;font-size:20px}header p{margin:6px 0 0;font-size:13px;opacity:.85}"
    "main{padding:20px 28px 60px;max-width:1180px;margin:0 auto}"
    ".banner{padding:12px 16px;border-radius:6px;font-weight:600;margin-bottom:18px}"
    ".banner.red{background:#fdecea;color:#b3261e;border:1px solid #f3b8b2}"
    ".banner.ok{background:#e8f5e9;color:#1b5e20;border:1px solid #b7dfb9}"
    ".cards{display:flex;gap:14px;flex-wrap:wrap;margin-bottom:20px}"
    ".card{background:#fff;border:1px solid #dcdfe4;border-radius:8px;padding:14px 18px;min-width:120px}"
    ".card b{display:block;font-size:24px;margin-top:4px}"
    "section{background:#fff;border:1px solid #dcdfe4;border-radius:8px;padding:18px;margin-bottom:20px}"
    "h2{font-size:16px;margin:0 0 12px}"
    # 上传表单用四列固定网格：原来用 auto-fit，列数不确定，列宽忽宽忽窄、
    # 标签基线也对不齐。改成确定性布局后各列标签同高、输入框同高。
    ".row{display:grid;gap:14px;align-items:end;"
    "grid-template-columns:minmax(0,1.6fr) minmax(0,1fr) minmax(0,1fr) auto}"
    ".field{display:flex;flex-direction:column;gap:6px;min-width:0}"
    "label{font-size:13px;color:#444;display:block;line-height:20px}"
    ".row .field label{height:20px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}"
    "input,select{width:100%;height:36px;padding:0 9px;border:1px solid #c9ced6;"
    "border-radius:5px;font:inherit;box-sizing:border-box;background:#fff}"
    "input[type=file]{padding:6px 9px}"
    "textarea{width:100%;padding:8px 9px;border:1px solid #c9ced6;border-radius:5px;"
    "font:inherit;box-sizing:border-box;resize:vertical}"
    ".stack{display:grid;gap:12px;margin-top:14px}"
    ".slot{background:#fff;border:1px solid #dcdfe4;border-radius:8px;padding:14px;"
    "margin-bottom:12px}"
    ".slot h3{font-size:14px;margin:0 0 8px}"
    ".slot .asset{background:#fcfcfd}"
    ".picks{display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:12px}"
    ".thumb{width:100%;height:150px;object-fit:cover;border-radius:4px;display:block;"
    "background:#eef1f4;margin-bottom:8px}"
    ".caption-box{border-top:1px dashed #dcdfe4;margin-top:16px;padding-top:14px;"
    "display:grid;gap:10px}"
    ".checks{list-style:none;padding:0;margin:0;font-size:12px;display:flex;"
    "flex-wrap:wrap;gap:6px 18px}"
    ".checks li.ok{color:#1b5e20}"
    ".checks li.bad{color:#b3261e;font-weight:600}"
    "@media (max-width:820px){.row{grid-template-columns:minmax(0,1fr) minmax(0,1fr)}}"
    "button{background:#1f4e79;color:#fff;border:0;border-radius:5px;padding:9px 16px;cursor:pointer}"
    ".row button{height:36px;white-space:nowrap}"
    ".grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:12px}"
    ".asset{border:1px solid #e1e4e8;border-radius:6px;padding:12px;background:#fcfcfd}"
    ".asset h3{margin:0 0 6px;font-size:14px}"
    ".tag{display:inline-block;font-size:12px;padding:2px 8px;border-radius:10px;"
    "background:#eef2f7;color:#33475b}"
    ".tag.new{background:#e3f2fd;color:#0d47a1}"
    ".tag.cooling{background:#fff4e5;color:#9a5b00}"
    ".tag.lic{background:#e8f5e9;color:#1b5e20;margin-left:6px}"
    ".tag.lic-pending{background:#fdecea;color:#b3261e;margin-left:6px}"
    ".muted{color:#6b7280;font-size:12px}"
    # 禁用态必须仍然可读：早先用了近白字配浅灰底（对比度 1.42:1），
    # 按钮看着就是个灰块、标签根本读不出来。这里改成 4.8:1 的深灰字。
    "button[disabled]{background:#e4e7eb;color:#5b6472;border:1px solid #d3d7dd;"
    "cursor:not-allowed}"
    ".export-bar{display:flex;gap:10px;align-items:center;flex-wrap:wrap;"
    "margin-top:16px;padding-top:14px;border-top:1px dashed #dcdfe4}"
    ".ghost{background:#fff;color:#1f4e79;border:1px solid #1f4e79}"
    ".hint{font-size:12px;color:#9a5b00;margin-top:6px}"
    ".hint.bad{color:#b3261e}"
    ".hint.ok{color:#1b5e20}"
    # 勾选导出：卡片本身要能看出"选没选"，否则多张候选堆在一起分不清
    ".asset.picked{outline:2px solid #1f4e79;outline-offset:-2px;background:#f7fbff}"
    ".pick{display:flex;align-items:center;gap:6px;margin:0 0 8px;font-size:13px;"
    "color:#1f4e79;cursor:pointer}"
    ".pick input{width:16px;height:16px;margin:0;flex:0 0 auto;accent-color:#1f4e79}"
    # 素材清单预览：缩略图点开放大，视频直接播放；遮罩盖住整页，Esc 关闭
    ".thumb-btn{display:block;width:100%;padding:0;border:0;background:none;cursor:zoom-in;"
    "border-radius:4px}"
    ".thumb-btn:hover{opacity:.92}"
    # 视频封面：首帧 + 播放角标（手机视频多是 HEVC，浏览器 <video> 里没有画面）
    ".thumb-wrap{position:relative;display:block}"
    ".thumb-wrap .thumb{margin-bottom:0}"
    ".play-badge{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);"
    "width:44px;height:44px;border-radius:50%;background:rgba(15,23,42,.62);color:#fff;"
    "display:flex;align-items:center;justify-content:center;font-size:16px;pointer-events:none}"
    ".preview{position:fixed;inset:0;background:rgba(15,23,42,.78);z-index:50;"
    "display:flex;align-items:center;justify-content:center;padding:24px}"
    ".preview[hidden]{display:none}"
    ".preview-box{background:#fff;border-radius:8px;max-width:min(1100px,96vw);max-height:92vh;"
    "display:flex;flex-direction:column;gap:10px;padding:14px}"
    ".preview-head{display:flex;align-items:center;justify-content:space-between;gap:12px}"
    ".preview-head b{font-size:14px;word-break:break-all}"
    ".preview-body{overflow:auto;text-align:center;background:#0f172a;border-radius:6px;padding:8px}"
    ".preview-body img,.preview-body video{max-width:100%;max-height:72vh;display:block;"
    "margin:0 auto}"
    # 增删改查：卡片操作按钮与编辑面板
    ".asset-actions{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}"
    ".asset-actions button{padding:6px 10px;font-size:12px}"
    ".asset-actions button.danger{background:#b3261e}"
    ".editor-box{width:min(680px,96vw);max-height:92vh;overflow:auto}"
    ".editor-box .field{margin-bottom:10px}"
    # 按平台召回规则面板（内容很长：面板自己在窗口内滚动，鼠标滚轮可用）
    ".rules-box{width:min(900px,96vw);max-height:92vh;overflow:auto}"
    ".rules-box .field{margin-bottom:10px}"
    ".slot-rule{border:1px solid #e2e6ea;border-radius:6px;padding:10px 12px;margin-bottom:10px;"
    "background:#fbfcfd}"
    ".slot-rule h4{margin:0 0 8px;font-size:13px;color:#1f4e79}"
    ".slot-rule .row{margin-bottom:6px}"
    ".slot-rule .rs-handle{cursor:grab;display:inline-block;margin-right:8px;color:#8aa0b6;user-select:none;font-size:15px;line-height:1}"
    ".slot-rule.dragging{opacity:.55;border:1px dashed #1f4e79}"
    ".slot-rule.drag-over{border-color:#1f4e79;background:#eef5fc}"
    ".closed{position:fixed;inset:0;z-index:120;background:#0f172a;color:#f8fafc;display:flex;align-items:center;justify-content:center;padding:24px}"
    ".closed[hidden]{display:none}"
    ".closed-box{max-width:560px;text-align:center}"
    ".closed-box h2{margin:0 0 12px;font-size:20px}"
    ".closed-box p{margin:0 0 10px;font-size:14px;color:#cbd5e1}"
    "</style></head><body>"
    "<header><h1>Pulse 素材库控制台</h1>"
    "<p>品牌级素材池：沧州菲美得 ｜ 冷却 15 天 ｜ 新图优先召回 ｜ 容量低于 112 张红色预警</p>"
    "<p style='margin-top:8px'><a href='/pipeline' style='color:#cfe0f5'>"
    "前往内容流水线（审批台）→</a></p>"
    "</header><main>"
    "<div id='banner' class='banner ok'>加载中…</div>"
    # 运行中的进程 import 的是启动那一刻的代码；磁盘上的版本更新后，页面必须提醒重启
    "<div class='banner red' id='code-stale' style='display:none'></div>"
    "<div class='cards' id='cards'></div>"
    "<section><h2>三步上手</h2><p>"
    "第一步：在「上传实拍素材入库」里选好品类，把电脑里的产品实拍图或视频选进来；页面会自动识别画面内容。<br/>"
    "识别成功前，「上传并入库」按钮是<span class='muted'>灰色、点不动</span>的；"
    "识别成功后会变成蓝色，这时才能点。<br/>"
    "第二步：看最上方的横幅——绿色表示素材充足；红色表示可用图片少于 112 张（约一周用量），需要尽快补拍。<br/>"
    "第三步：某张图被内容用掉后，点它卡片上的“标记已用于内容”，这张图 15 天内不会再被选中。"
    "</p></section>"
    "<section><h2>上传实拍素材入库（图片 / 视频 / PSD）</h2>"
    "<p class='muted'>入库许可：素材必须先通过视觉识别。识别没成功，按钮保持灰色，无法入库。<br/>"
    "视频接口本身不支持视频输入，系统会自动抽 4 张静帧送识别（成本约等于一张原图）。<br/>"
    "Photoshop 文档（.psd）会先解出合并图再送识别与预览，导出时另存一份同画面的 PNG。</p>"
    "<div><button type='button' id='vision-check-btn' class='ghost'>视觉模型自检</button>"
    "<span class='hint' id='vision-check-result'></span></div>"
    "<form id='upload'>"
    "<div class='row'>"
    "<div class='field'><label>图片文件</label>"
    "<input type='file' name='file' accept='image/*,video/*,.psd' required/></div>"
    "<div class='field'><label>品类 process</label>"
    "<select name='process' id='process-select' required></select></div>"
    "<div class='field'><label>子类 sub_process</label>"
    # 子类**不能**加 required：像「人员」这种没有子目录的品类，唯一选项的值就是
    # 空字符串，浏览器会把空值判成"未选择"进而拦下整张表单（2026-09-15 的入库 BUG）。
    "<select name='sub_process' id='sub-process-select'></select></div>"
    "<div class='field'><label>入库许可</label>"
    "<button type='submit' id='upload-btn' disabled>上传并入库</button>"
    "</div></div>"
    "<div class='hint' id='upload-gate'>请先选择图片，识别成功后按钮才会变亮。</div>"
    "<div class='hint' id='category-note'></div>"
    # 来源与授权：这几项直接决定素材的 license_status，是事后被问"这张图哪来的、
    # 谁授权的"时唯一的凭证。除"自己拍摄"外，没有授权依据一律不许入库（FR-5）。
    "<div class='row' style='grid-template-columns:minmax(0,1.2fr) minmax(0,2fr) "
    "minmax(0,1fr);margin-top:14px'>"
    "<div class='field'><label>素材来源</label>"
    "<select name='source_type' id='source-type-select'>"
    + "".join(
        f"<option value='{key}'>{label}</option>" for key, label in SOURCE_TYPE_LABELS.items()
    )
    + "</select></div>"
    "<div class='field'><label>授权依据（客户提供 / 图库 / 其他来源必填）</label>"
    "<input name='authorization' id='authorization-input' "
    "placeholder='例如 客户 XX 2026-09 邮件授权，仅限官网与领英使用'/></div>"
    "<div class='field'><label>上传人</label>"
    "<input name='uploaded_by' id='uploaded-by-input' placeholder='自己的名字'/></div>"
    "</div>"
    "<div class='hint' id='license-note'>自己拍摄的图记为公司自有；"
    "客户提供 / 付费图库记为客户授权（licensed）；其他来源记为授权待确认（pending），"
    "可以入库但不会被发布选用。</div>"
    "<input type='hidden' name='vision_ticket' id='vision-ticket' value=''/>"
    "<div id='describe-box' class='stack' style='display:none'>"
    "<div class='field'><label>自动生成的摘要（可直接修改）</label>"
    "<input name='summary'/></div>"
    "<div class='field'><label>自动生成的关键词（逗号分隔，可直接修改）</label>"
    "<input name='keywords'/></div>"
    "<div class='field'><label>自动生成的细节说明（可直接修改）</label>"
    "<textarea name='details' rows='4'></textarea></div>"
    "</div></form>"
    "<p class='muted' id='describe-status'>选择图片后会自动识别并生成描述，不需要手填。</p>"
    "<p class='muted' id='upload-msg'></p></section>"
    "<section><h2>按平台召回素材</h2>"
    "<p class='muted'>按《四平台推荐风格与方式报告》里各平台要求的画面位次逐格挑图。"
    "某一格没有合适素材时会直接提示需要补拍，不会拿别的图凑数。<br/>"
    "一格里若有多张候选，勾选真正要用的那张：只有勾选的素材会导出、才会进入 15 天冷却。"
    "点候选图的缩略图可以先放大看原图，不影响勾选。</p>"
    "<form id='recall'><div class='row'>"
    "<div class='field'><label>目标平台</label>"
    "<select name='platform' id='platform-select'></select></div>"
    "<div class='field'><label>每格返回条数</label>"
    "<input name='top_k' type='number' value='' min='1' max='10' placeholder='留空＝按平台规则'/></div>"
    "<div class='field'><label>补充关键词（选填）</label>"
    "<input name='query' placeholder='例如 壳体 配重 管件'/></div>"
    "<div class='field'><label>操作</label>"
    "<button type='submit'>执行召回</button></div>"
    "<div class='field'><label>规则</label>"
    "<button type='button' class='ghost' id='rules-btn'>调整召回规则</button></div>"
    "</div></form>"
    "<div class='hint' id='platform-summary'></div>"
    "<div class='hint' id='rules-status'></div>"
    "<div class='hint' id='recall-shortfall'></div>"
    "<div id='recall-result'></div>"
    "<div class='export-bar'>"
    "<button type='button' id='export-btn' disabled>导出选中的素材</button>"
    "<button type='button' id='pick-all' class='ghost' disabled>全选</button>"
    "<button type='button' id='pick-none' class='ghost' disabled>全不选</button>"
    "<button type='button' id='export-open' style='display:none'>复制导出文件夹路径</button>"
    "<span class='hint' id='export-status'>请先执行召回，再勾选要导出的素材"
    "（只有导出的素材进入 15 天冷却）。</span></div>"
    "<div class='caption-box' id='caption-box' style='display:none'>"
    "<div id='caption-head'></div>"
    "<div class='field'><label>补充要求（选填，例如“突出机床床身与导轨面”）</label>"
    "<input id='caption-note'/></div>"
    "<div class='field'><label>正文语言</label>"
    "<select id='caption-lang' style='max-width:220px'></select>"
    "<span class='hint' id='caption-lang-hint'></span></div>"
    "<div class='field'><label>双语帖</label>"
    "<label style='display:flex;align-items:center;gap:6px;margin:0;font-size:14px'>"
    "<input type='checkbox' id='caption-bilingual' style='width:auto;margin:0'/>"
    " 双语帖（同一帖里两段，标签只出现一次）</label>"
    "<div id='caption-pair' style='display:flex;align-items:center;gap:8px;margin-top:6px;display:none'>"
    "<select id='caption-pair-a' style='max-width:140px'></select>"
    "<span class='muted'>+</span>"
    "<select id='caption-pair-b' style='max-width:140px'></select>"
    "</div>"
    "<span class='hint' id='caption-pair-hint'>勾选后可自选两段语言（第一段在前，两段不能相同）；"
    "不勾选则按“正文语言”只生成一段。</span></div>"
    "<div><button type='button' id='caption-btn'>按该平台模式生成短文</button> "
    "<button type='button' id='caption-copy'>复制短文</button></div>"
    "<div class='hint' id='caption-status'></div>"
    "<div class='field'><label>短文正文（可编辑，改完直接复制发布）</label>"
    "<textarea id='caption-text' rows='10'></textarea></div>"
    "<ul class='checks' id='caption-checks'></ul>"
    "<div class='field' id='caption-comment-wrap' style='display:none'>"
    "<label>第一条评论（链接放这里，正文不放）</label>"
    "<textarea id='caption-comment' rows='2'></textarea></div>"
    "<div class='field' id='caption-zh-wrap' style='display:none'>"
    "<label>中文母版（供审校与复用，不外发）<span class='hint' id='caption-zh-hint'></span></label>"
    "<textarea id='caption-zh' rows='6'></textarea></div>"
    "</div></section>"
    "<section><h2>素材清单</h2>"
    "<p class='muted'>点缩略图可放大预览；每张卡片都可以编辑描述、换品类或删除"
    "（删除会移入素材库旁边的「Pulse回收站」，可手工找回）。</p>"
    "<div class='row'>"
    "<div class='field'><label>搜索（文件名 / 描述 / 关键词）</label>"
    "<input id='asset-filter' placeholder='例如 床身 导轨'/></div>"
    "<div class='field'><label>状态</label>"
    "<select id='asset-status'><option value=''>全部</option>"
    "<option value='new'>可用（新图）</option><option value='legacy'>可用（老图）</option>"
    "<option value='cooling'>冷却中</option></select></div>"
    "<div class='field'><label>显示</label><span class='hint' id='asset-count'></span></div>"
    "<div class='field'><label>操作</label>"
    "<button type='button' class='ghost' id='asset-refresh'>刷新清单</button></div>"
    "</div>"
    "<p class='hint' id='asset-msg'></p>"
    "<div class='grid' id='assets'></div></section>"
    "<div id='closed' class='closed' hidden><div class='closed-box'>"
    "<h2>控制台已关闭</h2>"
    "<p>后台控制台窗口已经退出，这个页面不会再更新，也不会再操作素材库。</p>"
    "<p><button type='button' id='closed-close'>关闭这个标签页</button></p>"
    "<p class='muted'>如果按钮没反应，是浏览器不允许网页自己关标签，请按 Ctrl+W。</p>"
    "<p class='muted'>控制台重新启动后，这个页面会自动刷新恢复。</p>"
    "<p class='muted'>重新使用时，双击桌面上的「Pulse素材库」启动器。</p>"
    "</div></div>"
    "</main>"
    "<div id='preview' class='preview' hidden>"
    "<div class='preview-box'>"
    "<div class='preview-head'><b id='preview-name'></b> "
    "<button type='button' class='ghost' id='preview-close'>关闭（Esc）</button></div>"
    "<div class='preview-body' id='preview-body'></div>"
    "<p class='muted' id='preview-info'></p>"
    "</div></div>"
    "<div id='editor' class='preview' hidden>"
    "<div class='preview-box editor-box'>"
    "<div class='preview-head'><b id='editor-title'>编辑素材</b> "
    "<button type='button' class='ghost' id='editor-close'>取消（Esc）</button></div>"
    "<div class='field'><label>文件名</label><span class='hint' id='editor-file'></span></div>"
    "<div class='field'><label>摘要（一句话，召回匹配用）</label>"
    "<input id='editor-summary'/></div>"
    "<div class='field'><label>细节说明（画面内容，越具体越容易被搜到）</label>"
    "<textarea id='editor-details' rows='5'></textarea></div>"
    "<div class='field'><label>关键词（逗号分隔）</label><input id='editor-keywords'/></div>"
    "<div class='row'>"
    "<div class='field'><label>品类</label><select id='editor-process'></select></div>"
    "<div class='field'><label>子类</label><select id='editor-sub'></select></div>"
    "</div>"
    "<div><button type='button' id='editor-save'>保存修改</button> "
    "<span class='hint' id='editor-status'></span></div>"
    "</div></div>"
    "<div id='rules' class='preview' hidden>"
    "<div class='preview-box rules-box'>"
    "<div class='preview-head'><b id='rules-title'>调整召回规则</b> "
    "<button type='button' class='ghost' id='rules-close'>关闭（Esc）</button></div>"
    "<p class='muted' id='rules-path'></p>"
    "<div class='row'>"
    "<div class='field'><label>这个平台是否召回</label>"
    "<label class='pick'><input type='checkbox' id='rules-enabled'/> 启用（取消勾选＝暂停这个平台）</label></div>"
    "<div class='field'><label>平台状态（显示在召回结果上）</label>"
    "<input id='rules-status-text' placeholder='例如 本月主推 / 暂停'/></div>"
    "</div>"
    "<div class='row'>"
    "<div class='field'><label>每格返回条数</label>"
    "<input id='rules-top-k' type='number' min='1' max='10' placeholder='留空＝默认 1'/></div>"
    "<div class='field'><label>冷却天数</label>"
    "<input id='rules-cooldown' type='number' min='0' max='90' placeholder='留空＝默认 15（0＝不冷却）'/></div>"
    "<div class='field'><label>新图加权倍数</label>"
    "<input id='rules-boost' type='number' min='0.5' max='5' step='0.1' placeholder='留空＝默认 2'/></div>"
    "</div>"
    "<div class='field'><label>排除品类（逗号分隔，例如 人员,生产流程/发泡）</label>"
    "<input id='rules-exclude'/></div>"
    "<div class='field'><label>补充检索词（逗号分隔，加到每一格的匹配里）</label>"
    "<input id='rules-terms'/></div>"
    "<div class='field'><label>位次规则（留空＝沿用平台默认；格数可增可减，按住 ≡ 可拖动换顺序，改完点保存生效）</label>"
    "<div id='rules-slots'></div>"
    "<div class='hint' id='rules-count'></div>"
    "<button type='button' class='ghost' id='rules-add-slot'>＋ 增加一格</button></div>"
    "<div><button type='button' id='rules-save'>保存规则</button> "
    "<button type='button' class='ghost' id='rules-reset'>恢复默认</button> "
    "<span class='hint' id='rules-msg'></span></div>"
    "</div></div><script>"
    # 转义必须覆盖引号：页面上有大量 data-* 属性与标题都用单引号包着文件名/品类名，
    # 只靠 textContent 回读 innerHTML 的方法不转义引号，一个带引号的文件名就能闭合属性。
    "function esc(v){var s=v==null?'':String(v);"
    "return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')"
    '.replace(/"/g,"&quot;").replace(/\'/g,"&#39;");}'
    "var visionTicket='';"
    "var categories=[];"
    "function optionHtml(value,label,selected){return \"<option value='\"+esc(value)+\"'\""
    "+((String(value)===String(selected))?\" selected\":'')+\">\"+esc(label)+\"</option>\";}"
    "function fillProcessOptions(selected){var sel=document.getElementById('process-select');"
    "if(!sel){return;}var seen=[];"
    "categories.forEach(function(c){if(seen.indexOf(c.process)<0){seen.push(c.process);}});"
    "sel.innerHTML=seen.map(function(p){return optionHtml(p,p,selected||seen[0]);}).join('');"
    "fillSubOptions(sel.value,'');}"
    "function fillSubOptions(process,selected){var sel=document.getElementById('sub-process-select');"
    "if(!sel){return;}var subs=categories.filter(function(c){return c.process===process;});"
    "sel.innerHTML=subs.length?subs.map(function(c){var v=c.sub_process;"
    "return optionHtml(v,v?(v+'（'+c.count+'）'):'（无子类）',selected);}).join('')"
    ":optionHtml('','（无子类）','');}"
    "function applyCategories(list){if(!list||!list.length){return;}"
    "categories=list;var sel=document.getElementById('process-select');"
    "if(sel&&!sel.options.length){fillProcessOptions('');}}"
    "function syncSubOptions(){var p=document.getElementById('process-select');"
    "if(p){fillSubOptions(p.value,'');}}"
    "function chosenProcess(){var p=document.getElementById('process-select');return p?p.value:'';}"
    "function chosenSub(){var s=document.getElementById('sub-process-select');return s?s.value:'';}"
    "var platforms=[];"
    "var lastRecall=null;"
    "var lastCaption=null;"
    "var exportSlots=[];"
    "var selectedIds={};"
    # 导出成功后状态栏要一直显示导出结果：生成短文之类的异步动作结束时会刷新一次
    # 按钮/文案，如果顺手重写状态栏，用户就会看到"已勾选 7 / 8 张素材…"的旧提示，
    # 像是导出被撤销了。记住结果，只有勾选集合真的变了才恢复成勾选提示。
    "var exportedStatusText='';var exportedStatusClass='hint';var exportedSig='';"
    "var lastAssets=[];"
    "var editingId='';"
    "function selectedSlots(){return exportSlots.filter(function(s){"
    "return !!selectedIds[s.asset_id];});}"
    "function selectionSig(){return selectedSlots().map(function(s){"
    "return s.asset_id;}).sort().join(',');}"
    "function toggleCard(box,on){var card=box&&box.closest?box.closest('.asset'):null;"
    "if(card){card.className='asset'+(on?' picked':'');}}"
    "function setAllPicked(on){exportSlots.forEach(function(s){"
    "if(on){selectedIds[s.asset_id]=true;}else{delete selectedIds[s.asset_id];}});"
    "var boxes=document.querySelectorAll('#recall-result .pick-box');"
    "for(var i=0;i<boxes.length;i++){boxes[i].checked=on;toggleCard(boxes[i],on);}"
    "syncPickState();}"
    "function syncPickButtons(){var n=selectedSlots().length;"
    "var btn=document.getElementById('export-btn');"
    "if(btn){btn.disabled=n===0;btn.textContent=n?('导出选中的 '+n+' 张素材'):'导出选中的素材';}"
    "var all=document.getElementById('pick-all');"
    "if(all){all.disabled=exportSlots.length===0||n===exportSlots.length;}"
    "var none=document.getElementById('pick-none');if(none){none.disabled=n===0;}}"
    "function syncPickState(){syncPickButtons();var n=selectedSlots().length;"
    "var status=document.getElementById('export-status');"
    "if(!status||!exportSlots.length){return;}"
    "if(exportedStatusText&&selectionSig()===exportedSig){"
    "status.className=exportedStatusClass;status.textContent=exportedStatusText;return;}"
    "exportedStatusText='';"
    "status.className='hint';"
    "status.textContent='已勾选 '+n+' / '+exportSlots.length"
    "+' 张素材（按位次顺序导出；未勾选的不导出，也不进冷却）。';"
    "if(lastCaption){status.textContent+='导出会连文案一起写进文件夹。';"
    "if(lastCaption.material_count!==n){status.textContent+='注意：短文是按 '"
    "+lastCaption.material_count+' 张素材生成的，与本次勾选的 '+n+' 张不一致，建议重新生成短文。';}}}"
    "function renderExportButton(d){var btn=document.getElementById('export-btn');"
    "exportSlots=[];selectedIds={};"
    "exportedStatusText='';exportedSig='';"
    "document.getElementById('export-open').style.display='none';"
    "if(!d.platform||!d.picks||!d.picks.length){btn.disabled=true;"
    "btn.textContent='导出选中的素材';"
    "document.getElementById('pick-all').disabled=true;"
    "document.getElementById('pick-none').disabled=true;"
    "document.getElementById('export-status').className='hint';"
    "document.getElementById('export-status').textContent='请先执行召回，再勾选要导出的素材。';return;}"
    "(d.slots||[]).forEach(function(s){"
    "(s.picks||[]).forEach(function(p){"
    "exportSlots.push({order:s.order,role:s.role,asset_id:p.asset_id});"
    "selectedIds[p.asset_id]=true;});});"
    "syncPickState();}"
    "function renderCaptionPanel(d){var box=document.getElementById('caption-box');"
    "if(!d.platform||!d.picks||!d.picks.length){box.style.display='none';return;}"
    "box.style.display='grid';"
    "var key=d.platform.key;var spec=(captionSpecs.filter(function(s){return s.key===key;})[0])||{};"
    "document.getElementById('caption-head').innerHTML=\"<h3>\"+esc(d.platform.name)"
    "+\" 短文（按报告模式生成）</h3>\"+(spec.structure_text?(\"<p class='muted'>结构：\""
    "+esc(spec.structure_text)+\" ｜ 长度：\"+esc(spec.length_text)+\" ｜ 标签 \"+spec.hashtag_min"
    "+\"–\"+spec.hashtag_max+\" 个 ｜ \"+esc(spec.link_rule)+\"</p>\"):'');"
    "document.getElementById('caption-text').value='';"
    "document.getElementById('caption-checks').innerHTML='';"
    "document.getElementById('caption-comment-wrap').style.display='none';"
    "document.getElementById('caption-zh-wrap').style.display='none';"
    "var langSel=document.getElementById('caption-lang');if(langSel){langSel.value='';}"
    "var biSel=document.getElementById('caption-bilingual');if(biSel){biSel.checked=false;}"
    "var pairBox=document.getElementById('caption-pair');if(pairBox){pairBox.style.display='none';}"
    "var langHint=document.getElementById('caption-lang-hint');"
    "if(langHint){langHint.textContent=spec.language"
    "?('平台默认：'+captionLangLabel(spec.language)+'；可改成别的语言再生成。'):'可选英语/中文/俄语。';}"
    "document.getElementById('caption-status').textContent="
    "'召回结果已就绪（'+d.picks.length+' 张，默认全选；可在上面取消不要的图），点这个按钮生成。';}"
    "var captionSpecs=[];"
    "var captionLanguages=[];"
    "function applyCaptionSpecs(list){if(list&&list.length){captionSpecs=list;}}"
    "function captionLangLabel(key){"
    "var hit=captionLanguages.filter(function(x){return x.key===key;})[0];"
    "return hit?hit.label:(key||'');}"
    "function applyCaptionLanguages(list){"
    "if(list&&list.length){captionLanguages=list;}"
    "var sel=document.getElementById('caption-lang');"
    "if(!sel){return;}"
    # 刷新状态（每次操作后都会发生）不能把用户刚选的语言/双语段位重置回默认
    "var keepLang=sel.value;"
    "sel.innerHTML=\"<option value=''>跟随平台默认</option>\"+captionLanguages.map(function(x){"
    "return \"<option value='\"+esc(x.key)+\"'>\"+esc(x.label)+\"（\"+esc(x.key)+\"）</option>\";}).join('');"
    "if(keepLang){sel.value=keepLang;}"
    "var pa=document.getElementById('caption-pair-a'),pb=document.getElementById('caption-pair-b');"
    "if(pa&&pb){var keepA=pa.value,keepB=pb.value;"
    "var opts=captionLanguages.map(function(x){return \"<option value='\"+esc(x.key)+\"'>\"+esc(x.label)+\"</option>\";}).join('');"
    "pa.innerHTML=opts;pb.innerHTML=opts;pa.value=keepA||'en';pb.value=keepB||'zh';"
    "if(!pa.value){pa.value='en';}if(!pb.value){pb.value='zh';}}"
    "}"
    "function applyPlatforms(list){if(!list||!list.length){return;}platforms=list;renderPlatformOptions();}"
    "var recallRules={};"
    "function platformLabel(p){var r=recallRules[p.key]||'';var extra='';"
    "if(r&&r.enabled===false){extra='　[已暂停]';}else if(r&&r.customized){extra='　[已自定义]';}"
    "return p.name+'（'+p.priority+'）'+extra;}"
    "function renderPlatformOptions(){var sel=document.getElementById('platform-select');"
    "if(!sel||!platforms.length){return;}var cur=sel.value;"
    "sel.innerHTML=platforms.map(function(p){return optionHtml(p.key,platformLabel(p),cur||platforms[0].key);}).join('');"
    "updateRulesHint();}"
    "function updateRulesHint(){var hint=document.getElementById('rules-status');"
    "var sel=document.getElementById('platform-select');if(!hint||!sel){return;}"
    "var r=recallRules[sel.value];if(!r){hint.className='hint';hint.textContent='';return;}"
    "if(r.enabled===false){hint.className='hint bad';"
    "hint.textContent='这个平台当前已暂停召回（状态：'+(r.status||'暂停')+'）。点「调整召回规则」可以恢复。';}"
    "else if(r.customized){hint.className='hint ok';"
    "hint.textContent='这个平台用的是自定义规则（状态：'+(r.status||'默认')+'）；点「调整召回规则」可以再改或恢复默认。';}"
    "else{hint.className='hint';hint.textContent='这个平台用的是报告里的默认规则。';}}"
    "function applyRecallRules(map){if(map){recallRules=map;}renderPlatformOptions();}"
    "function setGate(on,text,bad){var b=document.getElementById('upload-btn');"
    "if(b){b.disabled=!on;}"
    "var g=document.getElementById('upload-gate');"
    "if(g){g.className='hint'+(bad?' bad':(on?' ok':''));g.textContent=text;}"
    "if(!on){visionTicket='';var t=document.getElementById('vision-ticket');"
    "if(t){t.value='';}}"
    "}"
    "function previewKind(name){return /\\.(mp4|webm|mov|avi|mkv|m4v)$/i.test(String(name||''))"
    "?'video':'image';}"
    # 清单里的缩略图：点一下就在遮罩里放大；视频用首帧当封面（HEVC 在浏览器里没有画面）
    "function videoCover(a){var url='/api/asset-poster?asset_id='+encodeURIComponent(a.asset_id);"
    "return \"<span class='thumb-wrap'><img class='thumb' loading='lazy' decoding='async'"
    " alt='' src='\"+url+\"'/><span class='play-badge'>\\u25b6</span></span>\";}"
    "function previewThumb(a){var kind=previewKind(a.file_name);"
    "var url=kind==='video'?('/api/asset-poster?asset_id='+encodeURIComponent(a.asset_id))"
    ":('/api/asset-thumb?asset_id='+encodeURIComponent(a.asset_id)+'&w=480');"
    "return \"<button type='button' class='thumb-btn' data-asset-id='\"+esc(a.asset_id)"
    "+\"' data-kind='\"+kind+\"' data-name='\"+esc(a.file_name)+\"' title='点击预览'>\""
    "+(kind==='video'?videoCover(a)"
    ":(\"<img class='thumb' loading='lazy' decoding='async' alt='' src='\"+url+\"'/>\"))+\"</button>\";}"
    "function assetCard(a,extra){var tag='tag'+(a.status==='new'?' new':(a.status==='cooling'?' cooling':''));"
    # 版权徽标：老素材(license_recorded=false)明确写"来源未登记"，别让它看起来像有授权；
    # pending 用红色，因为这种素材能入库但发不出去，等于白拍。
    "var lic=a.license_recorded?(a.license_status==='owned'?'自有素材'"
    ":(a.license_status==='licensed'?'已授权':'授权待确认')):'来源未登记';"
    "var licCls=a.license_status==='pending'||!a.license_recorded?'lic-pending':'lic';"
    "var licTag=\"<span class='tag \"+licCls+\"' title='版权溯源'>\"+esc(lic)+\"</span>\";"
    # 画面复核标记：只提示不阻断——他人商标要确认不侵权、客户文件涉密、防护缺失要补拍；
    # 后两个到发布前会被拦下，所以用红字。
    "var rf=a.review_flags||[];var reviewTags='';"
    "for(var i=0;i<rf.length;i++){var cls=(rf[i]==='customer_doc'||rf[i]==='safety_issue')?'lic-pending':'lic';"
    "reviewTags+=\"<span class='tag \"+cls+\"' title='入库时的画面复核提示'>\""
    "+esc((a.review_labels&&a.review_labels[i])||rf[i])+\"</span>\";}"
    "return \"<div class='asset'>\"+previewThumb(a)+\"<h3>\"+esc(a.file_name)"
    "+\"</h3><span class='\"+tag+\"'>\"+esc(a.status_label)"
    "+\"</span>\"+licTag+reviewTags+\"<p class='muted'>\"+esc(a.category)+\"</p><p>\"+esc(a.summary)"
    "+\"</p>\"+(extra||'')+\"</div>\";}"
    "function openPreview(id,name,kind){var box=document.getElementById('preview');"
    "var body=document.getElementById('preview-body');"
    "var url=kind==='video'?('/api/asset-video?asset_id='+encodeURIComponent(id))"
    ":('/api/asset-thumb?asset_id='+encodeURIComponent(id)+'&w=1600');"
    "body.innerHTML=(kind==='video')?(\"<video src='\"+url+\"' controls autoplay playsinline"
    " preload='auto'></video>\"):(\"<img alt='' src='\"+url+\"'/>\");"
    "document.getElementById('preview-name').textContent=name||'';"
    "document.getElementById('preview-info').textContent=(kind==='video')"
    "?'视频：可直接播放、拖动进度。点右上角「关闭」或按 Esc 回到列表。'"
    ":'点右上角「关闭」或按 Esc 回到列表；要拿这张图去用，就在上面的召回结果里勾选后导出。';"
    "box.hidden=false;document.body.style.overflow='hidden';}"
    "function closePreview(){var box=document.getElementById('preview');"
    "if(!box||box.hidden){return;}box.hidden=true;"
    "document.getElementById('preview-body').innerHTML='';"
    "document.body.style.overflow='';}"
    "function bindThumbPreview(id){var box=document.getElementById(id);"
    "if(!box){return;}box.addEventListener('click',function(e){"
    "var t=e.target;while(t&&t!==this){if(t.classList&&t.classList.contains('thumb-btn')){"
    "openPreview(t.getAttribute('data-asset-id'),t.getAttribute('data-name'),"
    "t.getAttribute('data-kind'));return;}t=t.parentNode;}});}"
    "bindThumbPreview('assets');"
    "bindThumbPreview('recall-result');"
    # 卡片按钮走事件委托：按钮由 innerHTML 拼出，asset_id 只经 esc 落进 data-*，
    # 不再拼进 onclick 的 JS 字符串里（文件名带引号就不会形成注入点）
    "function assetAction(e){var t=e.target;while(t&&t!==e.currentTarget){"
    "if(t.getAttribute){var act=t.getAttribute('data-action');if(act){"
    "var id=t.getAttribute('data-asset-id')||'';"
    "if(act==='edit'){openEditor(id);}else if(act==='mark-used'){markUsed(id);}"
    "else if(act==='remove'){removeAsset(id);}return;}}t=t.parentNode;}}"
    "document.getElementById('assets').addEventListener('click',assetAction);"
    "document.getElementById('preview-close').addEventListener('click',closePreview);"
    "document.getElementById('preview').addEventListener('click',function(e){"
    "if(e.target===this){closePreview();}});"
    "document.addEventListener('keydown',function(e){if(e.key==='Escape'){"
    "closePreview();closeEditor();closeRules();}});"
    # ---------- 素材清单：搜索过滤 + 编辑 + 删除 ----------
    "function assetFilterText(){var el=document.getElementById('asset-filter');"
    "return el?el.value.trim().toLowerCase():'';}"
    "function assetMatches(a){var q=assetFilterText();"
    "if(q){var hay=((a.file_name||'')+' '+(a.summary||'')+' '+(a.category||'')"
    "+' '+((a.keywords||[]).join(' '))).toLowerCase();"
    "if(hay.indexOf(q)<0){return false;}}"
    "var st=document.getElementById('asset-status');var want=st?st.value:'';"
    "if(want&&a.status!==want){return false;}return true;}"
    "function renderAssets(){var box=document.getElementById('assets');if(!box){return;}"
    "var rows=lastAssets.filter(assetMatches);"
    "box.innerHTML=rows.length?rows.map(function(a){"
    "var extra=\"<div class='asset-actions'>\""
    "+\"<button type='button' data-action='edit' data-asset-id='\"+esc(a.asset_id)+\"'>编辑</button>\""
    "+\"<button type='button' data-action='mark-used' data-asset-id='\"+esc(a.asset_id)"
    "+\"'>标记已用于内容</button>\""
    "+\"<button type='button' class='danger' data-action='remove' data-asset-id='\""
    "+esc(a.asset_id)+\"'>删除</button>\""
    "+\"</div>\";return assetCard(a,extra);}).join('')"
    ":(\"<p class='muted'>没有匹配的素材，换个关键词或状态试试。</p>\");"
    "var count=document.getElementById('asset-count');"
    "if(count){count.textContent=rows.length+' / '+lastAssets.length+' 张';}}"
    "function fillEditProcessOptions(process,sub){var sel=document.getElementById('editor-process');"
    "if(!sel){return;}var seen=[];"
    "categories.forEach(function(c){if(seen.indexOf(c.process)<0){seen.push(c.process);}});"
    "if(process&&seen.indexOf(process)<0){seen.push(process);}"
    "sel.innerHTML=seen.map(function(p){return optionHtml(p,p,process||seen[0]);}).join('');"
    "fillEditSubOptions(sel.value,sub);}"
    "function fillEditSubOptions(process,sub){var sel=document.getElementById('editor-sub');"
    "if(!sel){return;}var subs=categories.filter(function(c){return c.process===process;})"
    ".map(function(c){return c.sub_process;});"
    "if(sub&&subs.indexOf(sub)<0){subs.push(sub);}"
    "if(!subs.length){subs=[''];}sel.innerHTML=subs.map(function(s){"
    "return optionHtml(s,s||'（无子类）',sub||subs[0]);}).join('');}"
    "function openEditor(id){var a=lastAssets.filter(function(x){return x.asset_id===id;})[0];"
    "if(!a){return;}editingId=id;var gen=++uiGen.editor;"
    "document.getElementById('editor-title').textContent='编辑素材：'+a.file_name;"
    "document.getElementById('editor-file').textContent=a.file_name+' ｜ '+a.category"
    "+' ｜ '+a.status_label;"
    "document.getElementById('editor-summary').value=a.summary||'';"
    "document.getElementById('editor-details').value='';"
    "document.getElementById('editor-keywords').value=(a.keywords||[]).join(', ');"
    "document.getElementById('editor-status').textContent='正在读取描述…';"
    "fillEditProcessOptions(a.process,a.sub_process);"
    "document.getElementById('editor').hidden=false;document.body.style.overflow='hidden';"
    "fetch('/api/asset?asset_id='+encodeURIComponent(id))"
    ".then(function(r){return r.json();}).then(function(d){"
    "if(gen!==uiGen.editor||editingId!==id){return;}"
    "if(d&&d.ok&&d.asset){document.getElementById('editor-summary').value=d.asset.summary||'';"
    "document.getElementById('editor-details').value=d.details||'';}"
    "document.getElementById('editor-status').textContent='';})"
    ".catch(function(){if(gen===uiGen.editor){document.getElementById('editor-status').textContent='';}});}"
    "function closeEditor(){var box=document.getElementById('editor');"
    "if(box&&!box.hidden){box.hidden=true;}document.body.style.overflow='';editingId='';uiGen.editor++;}"
    "function saveAsset(){if(!editingId){return;}"
    "var status=document.getElementById('editor-status');status.className='hint';"
    "status.textContent='正在保存…';"
    "var body={asset_id:editingId,summary:document.getElementById('editor-summary').value,"
    "details:document.getElementById('editor-details').value,"
    "keywords:document.getElementById('editor-keywords').value,"
    "process:document.getElementById('editor-process').value,"
    "sub_process:document.getElementById('editor-sub').value};"
    "fetch('/api/asset-update',{method:'POST',headers:{'Content-Type':'application/json'},"
    "body:JSON.stringify(body)}).then(function(r){return r.json();}).then(function(d){"
    "var msg=document.getElementById('asset-msg');"
    "if(!d.ok){status.className='hint bad';"
    "status.textContent='保存失败：'+(d.error||'未知错误');return;}"
    "closeEditor();refresh();"
    "if(msg){msg.className='hint ok';msg.textContent='已更新：'+((d.asset&&d.asset.file_name)||'');}})"
    ".catch(function(){status.className='hint bad';status.textContent='保存失败，请重试。';});}"
    "function removeAsset(id){var a=lastAssets.filter(function(x){return x.asset_id===id;})[0];"
    "var name=a?a.file_name:id;"
    "if(!confirm('确定删除「'+name+'」？素材会移到「Pulse回收站」，需要时可以手工找回。')){return;}"
    "fetch('/api/asset-delete',{method:'POST',headers:{'Content-Type':'application/json'},"
    "body:JSON.stringify({asset_id:id})}).then(function(r){return r.json();})"
    ".then(function(d){var msg=document.getElementById('asset-msg');"
    "if(!d.ok){if(msg){msg.className='hint bad';"
    "msg.textContent='删除失败：'+(d.error||'未知错误');}return;}"
    "if(msg){msg.className='hint ok';"
    "msg.textContent='已删除：'+d.file_name+'（回收站：'+d.trash_dir+'）';}"
    "refresh();});}"
    "document.getElementById('editor-close').addEventListener('click',closeEditor);"
    "document.getElementById('editor-save').addEventListener('click',saveAsset);"
    "document.getElementById('editor').addEventListener('click',function(e){"
    "if(e.target===this){closeEditor();}});"
    "document.getElementById('editor-process').addEventListener('change',function(){"
    "fillEditSubOptions(this.value,'');});"
    "document.getElementById('asset-filter').addEventListener('input',renderAssets);"
    "document.getElementById('asset-status').addEventListener('change',renderAssets);"
    "document.getElementById('asset-refresh').addEventListener('click',refresh);"
    # 每次异步操作取一个令牌：换图/重新召回/刷新后，迟到的旧响应不允许再回写页面
    "var uiGen={refresh:0,editor:0,describe:0,caption:0,recall:0,rules:0,vision:0,export:0};"
    "function refresh(){var gen=++uiGen.refresh;"
    "fetch('/api/state').then(function(r){return r.json();}).then(function(d){"
    "if(gen!==uiGen.refresh){return;}"
    "var stale=document.getElementById('code-stale');"
    "if(stale){if(d.stale_code){stale.style.display='block';"
    "stale.textContent='控制台代码已更新到 '+d.code_version+'，当前窗口运行的还是 v'+d.version"
    "+'：请关闭这个控制台窗口后重新启动，再刷新本页（不重启看到的仍是旧版页面）。';}"
    "else{stale.style.display='none';}}"
    "applyCategories(d.categories);"
    "applyPlatforms(d.platforms);"
    "applyRecallRules(d.recall_rules);"
    "applyCaptionSpecs(d.caption_specs);applyCaptionLanguages(d.caption_languages);"
    "var c=d.capacity;var b=document.getElementById('banner');"
    "b.className='banner '+(c.alert==='red'?'red':'ok');"
    "b.textContent=(c.alert==='red'?('红色预警：可召回容量仅 '+c.available+' 张，低于阈值 '"
    "+c.threshold+' 张（约一周用量），请立即补充实拍素材。'):('容量正常：可召回 '+c.available+' 张 / 共 '"
    "+c.total+' 张（冷却中 '+c.cooling+' 张，新图 '+c.new+' 张）。'));"
    "var cards=[['可召回',c.available],['冷却中',c.cooling],['新图',c.new],['老图',c.legacy],"
    "['总量',c.total],['阈值',c.threshold]];"
    "document.getElementById('cards').innerHTML=cards.map(function(p){"
    "return \"<div class='card'>\"+p[0]+\"<b>\"+p[1]+\"</b></div>\";}).join('');"
    "lastAssets=d.assets;renderAssets();});}"
    "function markUsed(id){fetch('/api/usage',{method:'POST',headers:{'Content-Type':'application/json'},"
    "body:JSON.stringify({asset_id:id})}).then(refresh);}"
    "document.getElementById('upload').addEventListener('submit',function(e){e.preventDefault();"
    "if(!visionTicket){document.getElementById('upload-msg').textContent="
    "'请先等识别完成：识别成功后才能入库。';return;}"
    # 前端先挡一道：省得填完发现被 400 打回来。服务端仍然会再校验（前端不可信）。
    "var srcEl=document.getElementById('source-type-select');"
    "var authEl=document.getElementById('authorization-input');"
    "if(srcEl&&srcEl.value!=='self_shot'&&authEl&&!authEl.value.trim()){"
    "document.getElementById('upload-msg').textContent="
    "'这个来源必须填写授权依据（谁授权、授权范围、凭证在哪），否则不能入库。';return;}"
    "fetch('/api/assets',{method:'POST',body:new FormData(e.target)}).then(function(r){return r.json();})"
    ".then(function(d){document.getElementById('upload-msg').textContent="
    "d.ok?('已入库：'+d.file_name+'（'+d.asset_id+'）'"
    "+((d.review_labels&&d.review_labels.length)?('  画面复核：'+d.review_labels.join('、')"
    "+'（发布前需确认）'):'')):('失败：'+d.error);"
    "if(d.ok){var f=document.getElementById('upload');f.reset();"
    "document.getElementById('describe-box').style.display='none';"
    "document.getElementById('vision-ticket').value='';"
    "document.getElementById('describe-status').textContent="
    "'选择图片后会自动识别并生成描述，不需要手填。';"
    "setGate(false,'请先选择图片，识别成功后按钮才会变亮。',false);refresh();}});});"
    # 先查重再识别：重复素材在浏览器里就能算出来，连上传都省掉，更不会产生模型费用
    "function sha256Hex(file){"
    "if(!window.crypto||!crypto.subtle||!file.arrayBuffer){return Promise.resolve('');}"
    "return file.arrayBuffer()"
    ".then(function(buf){return crypto.subtle.digest('SHA-256',buf);})"
    ".then(function(hash){var bytes=new Uint8Array(hash);var out='';"
    "for(var i=0;i<bytes.length;i++){out+=('00'+bytes[i].toString(16)).slice(-2);}return out;})"
    ".catch(function(){return '';});}"
    "function markDuplicate(message){"
    "document.getElementById('describe-box').style.display='none';"
    "document.getElementById('describe-status').textContent="
    "'已跳过识别（内容重复，不产生模型费用），换一张再试。';"
    "setGate(false,message,true);}"
    "function describeFile(){var f=document.getElementById('upload');"
    "var file=f.querySelector('input[name=file]').files[0];"
    "var gen=++uiGen.describe;"
    "document.getElementById('vision-ticket').value='';"
    "document.getElementById('upload-msg').textContent='';"
    "if(!file){document.getElementById('describe-box').style.display='none';"
    "setGate(false,'请先选择图片，识别成功后按钮才会变亮。',false);return;}"
    "setGate(false,'正在校验是否重复…',false);"
    "document.getElementById('describe-status').textContent="
    "'先做内容查重：重复的素材不必再花钱识别。';"
    "sha256Hex(file).then(function(hash){"
    "if(!hash){return false;}"
    "return fetch('/api/precheck',{method:'POST',headers:{'Content-Type':'application/json'},"
    "body:JSON.stringify({hash:hash,size:file.size})})"
    ".then(function(r){return r.json();}).then(function(d){"
    # 用户已经换了文件：旧文件的查重结果作废，直接当作已处理，不再往下识别
    "if(gen!==uiGen.describe){return true;}"
    "if(d&&d.duplicate){markDuplicate(d.message);return true;}return false;});"
    "}).then(function(handled){if(handled||gen!==uiGen.describe){return;}runDescribe(file,gen);})"
    ".catch(function(){if(gen===uiGen.describe){runDescribe(file,gen);}});}"
    "function runDescribe(file,gen){if(gen===undefined){gen=uiGen.describe;}"
    "if(gen!==uiGen.describe){return;}"
    "var f=document.getElementById('upload');"
    "setGate(false,'正在识别…识别完成前不能入库。',false);"
    "var fd=new FormData();fd.append('file',file);"
    "fd.append('process',chosenProcess());fd.append('sub_process',chosenSub());"
    "document.getElementById('describe-status').textContent='正在识别并生成描述，请稍等…';"
    "fetch('/api/describe',{method:'POST',body:fd}).then(function(r){return r.json();}).then(function(d){"
    "if(gen!==uiGen.describe){return;}"
    "if(d.duplicate){markDuplicate(d.message);return;}"
    "if(!d.ok){document.getElementById('describe-status').textContent='自动生成失败：'+d.error;"
    "setGate(false,'视觉识别失败，无法入库。',true);return;}"
    "document.getElementById('describe-box').style.display='block';"
    "f.querySelector('input[name=summary]').value=d.summary||'';"
    "f.querySelector('input[name=keywords]').value=(d.keywords||[]).join(', ');"
    "f.querySelector('textarea[name=details]').value=d.details||'';"
    "var msg=d.source==='vision'?'已用视觉模型自动生成描述':"
    "'已按文件名与规格信息自动生成（未配置视觉模型，画面内容待补充）';"
    "if(d.vision_usage){msg+='。本次消耗 '+d.vision_usage;}"
    "if(d.warnings&&d.warnings.length){msg+='。提示：'+d.warnings.join('；');}"
    "if(d.review_labels&&d.review_labels.length){msg+='。画面复核：'+d.review_labels.join('、')"
    "+'（不影响入库，发布前需逐条确认）';}"
    "document.getElementById('describe-status').textContent=msg;"
    "if(d.process){var ps=document.getElementById('process-select');"
    "if(ps&&ps.value!==d.process){ps.value=d.process;}"
    "fillSubOptions(d.process,d.sub_process||'');}"
    "var note=document.getElementById('category-note');"
    "if(note){var how=d.category_source;"
    "note.textContent=how==='vision'?('品类由图片自动识别：'+d.process+(d.sub_process?('/'+d.sub_process):'')+'（可手动改）')"
    ":how==='keyword'?('视觉模型没给出品类，按识别出的关键词匹配为：'+d.process+(d.sub_process?('/'+d.sub_process):'')+'，请确认后入库')"
    ":how==='manual'?('沿用了你已选的品类：'+d.process+(d.sub_process?('/'+d.sub_process):''))"
    ":('没能判断出品类，请在上方手动选择后再入库。');"
    "note.className='hint'+(how==='none'?' bad':'');}"
    "if(d.vision_ticket){document.getElementById('vision-ticket').value=d.vision_ticket;"
    "visionTicket=d.vision_ticket;"
    "setGate(true,'视觉识别已完成，可以入库。',false);}"
    "else{setGate(false,d.vision_required===false?('视觉识别未完成，但当前已关闭入库校验，可直接入库。'):"
    "('视觉识别未完成，不能入库。'+(d.vision_error?('原因：'+d.vision_error+'　'):'')"
    "+'点上面的「视觉模型自检」看详细原因。'),"
    "d.vision_required!==false);}})"
    ".catch(function(){if(gen!==uiGen.describe){return;}"
    "document.getElementById('describe-status').textContent='自动生成失败，请重试。';"
    "setGate(false,'网络异常，视觉识别未完成，不能入库。',true);});}"
    "document.getElementById('upload').querySelector('input[name=file]')"
    ".addEventListener('change',describeFile);"
    "var processSelect=document.getElementById('process-select');"
    "if(processSelect){processSelect.addEventListener('change',function(){"
    "syncSubOptions();var note=document.getElementById('category-note');"
    "if(note&&!visionTicket){note.textContent='';}});}"
    "var subSelect=document.getElementById('sub-process-select');"
    "if(subSelect){subSelect.addEventListener('change',function(){"
    "var note=document.getElementById('category-note');"
    "if(note&&!visionTicket){note.textContent='';}});}"
    "document.getElementById('vision-check-btn').addEventListener('click',function(){"
    "var btn=this;if(btn.disabled){return;}btn.disabled=true;"
    "var out=document.getElementById('vision-check-result');"
    "out.className='hint';out.textContent='正在自检（会真实调用一次模型，约需几秒）…';"
    "fetch('/api/vision-check',{method:'POST',headers:{'Content-Type':'application/json'},"
    "body:'{}'}).then(function(r){return r.json();}).then(function(d){"
    "out.className='hint'+(d.ok?' ok':' bad');"
    "out.textContent=(d.ok?'✓ 视觉模型可用：':'✗ 视觉模型不可用（阶段 '+(d.stage||'?')+'）：')"
    "+d.message+(d.hint?('　建议：'+d.hint):'')"
    "+'　［模型 '+d.model+'｜地址 '+d.endpoint+'｜Key '"
    "+(d.key_configured?'已配置':'未配置')+'｜超时 '+d.timeout_s+' 秒］';})"
    ".catch(function(){out.className='hint bad';out.textContent='自检请求失败，请重试。';})"
    ".then(function(){btn.disabled=false;});"
    "});"
    "document.getElementById('caption-bilingual').addEventListener('change',function(){"
    "var on=this.checked;var box=document.getElementById('caption-pair');"
    "if(box){box.style.display=on?'flex':'none';}"
    "var a=document.getElementById('caption-pair-a'),b=document.getElementById('caption-pair-b');"
    "if(on&&a&&b){var base=document.getElementById('caption-lang').value;if(base){a.value=base;}"
    "if(a.value===b.value){b.value=(a.value==='zh')?'en':'zh';}"
    "var h=document.getElementById('caption-pair-hint');"
    "if(h){h.textContent='第一段用 '+captionLangLabel(a.value)+'，第二段用 '+captionLangLabel(b.value)+'；两段不能相同。';}}"
    "});"
    "['caption-pair-a','caption-pair-b'].forEach(function(id){var el=document.getElementById(id);"
    "if(!el){return;}el.addEventListener('change',function(){"
    "var a=document.getElementById('caption-pair-a').value,b=document.getElementById('caption-pair-b').value;"
    "var h=document.getElementById('caption-pair-hint');if(!h){return;}"
    "h.textContent=(a===b)?'两段语言相同了，请换一种。':('第一段用 '+captionLangLabel(a)+'，第二段用 '+captionLangLabel(b)+'；两段不能相同。');});});"
    "document.getElementById('caption-btn').addEventListener('click',function(){"
    "if(!lastRecall||!lastRecall.platform){return;}"
    "var btn=this;if(btn.disabled){return;}"
    # 记下这次请求针对的召回批次：期间若重新召回，旧结果一律作废
    "var recall=lastRecall;var gen=++uiGen.caption;"
    "var status=document.getElementById('caption-status');"
    # 短文只描述本次真正勾选的素材：取消勾选的图不该出现在文案里
    "var picked=selectedSlots();"
    "if(!picked.length){status.textContent='请先在上面的召回结果里勾选要用的素材。';return;}"
    "var biOn=document.getElementById('caption-bilingual').checked;"
    "var pairA=document.getElementById('caption-pair-a').value,pairB=document.getElementById('caption-pair-b').value;"
    "if(biOn&&pairA===pairB){status.textContent='双语的两段语言不能相同，请换一种。';return;}"
    "status.textContent='正在生成，请稍等…';"
    "btn.disabled=true;"
    "fetch('/api/caption',{method:'POST',headers:{'Content-Type':'application/json'},"
    "body:JSON.stringify({platform:lastRecall.platform.key,"
    "asset_ids:picked.map(function(p){return p.asset_id;}),"
    "language:document.getElementById('caption-lang').value,"
    "bilingual:document.getElementById('caption-bilingual').checked,"
    "pair:document.getElementById('caption-bilingual').checked?[document.getElementById('caption-pair-a').value,document.getElementById('caption-pair-b').value]:[],"
    "extra_note:document.getElementById('caption-note').value})})"
    ".then(function(r){return r.json();}).then(function(d){"
    "if(gen!==uiGen.caption||lastRecall!==recall){return;}"
    "if(!d.ok){status.textContent='生成失败：'+d.error;return;}"
    "lastCaption=d;"
    "document.getElementById('caption-text').value=d.full_text||d.text;"
    "document.getElementById('caption-checks').innerHTML=(d.checks||[]).map(function(c){"
    "return \"<li class='\"+(c.ok?'ok':'bad')+\"'>\"+(c.ok?'✓':'！')+esc(c.name)+'：'"
    "+esc(c.detail)+'</li>';}).join('');"
    "var zh=d.text_zh||d.text_en||'';document.getElementById('caption-zh').value=zh;"
    "document.getElementById('caption-zh-wrap').style.display=(d.language==='zh')?'none':'flex';"
    "var zhHint=document.getElementById('caption-zh-hint');"
    "if(zhHint){zhHint.textContent=(d.language==='zh')?'':'（这段中文会随导出一起写进文案.txt）';}"
    "if(d.first_comment){document.getElementById('caption-comment').value=d.first_comment;"
    "document.getElementById('caption-comment-wrap').style.display='flex';}"
    "status.textContent='已按 '+d.platform_name+' 模式生成（'"
    "+(d.bilingual?('双语：'+captionLangLabel(d.language)+' + '+captionLangLabel(d.alt_language)):('正文语言：'+captionLangLabel(d.language)))"
    "+'，'+d.char_count+' 字符，基于 '+d.material_count+' 张素材）。'"
    "+(d.warnings&&d.warnings.length?('提示：'+d.warnings.join('；')):'');"
    # 只刷新按钮状态，不重写导出状态栏：否则会把"已导出…"冲回"已勾选 7 / 8…"
    "syncPickButtons();"
    "}).catch(function(){status.textContent='生成失败，请重试。';}).then(function(){btn.disabled=false;});});"
    "document.getElementById('caption-copy').addEventListener('click',function(){"
    "var text=document.getElementById('caption-text');"
    "if(!text.value){return;}text.select();"
    "try{navigator.clipboard.writeText(text.value);}catch(e){document.execCommand('copy');}"
    "document.getElementById('caption-status').textContent='短文已复制到剪贴板。';});"
    # ---------- 按平台召回规则：随时改、随时恢复默认 ----------
    "var rulesState=null;var rulesPlatform='';"
    # esc 已覆盖双引号，属性值统一走它即可（保留 att 这个名字给属性场景用）
    "function att(v){return esc(v);}"
    "function splitTerms(text){return String(text||'').split(/[,，]/).map(function(s){"
    "return s.trim();}).filter(function(s){return !!s;});}"
    "function kindOptions(selected){return [['','不限'],['image','只图片'],['video','只视频']]"
    ".map(function(p){return optionHtml(p[0],p[1],selected||'');}).join('');}"
    "function rulesSlotHtml(item){var e=item.effective||{};var d=item.defaults||{};var o=e.order||0;"
    # defText 存**原文**：进 data-def 时转义一次，进 <span> 时再转义一次；
    # 若先把 defText 转义好，二次转义会把 &amp; 当字面文本显示出来
    "var defText=item.is_new?'（新增格：按需填写）':('（默认角色：'+(d.role||'')"
    "+'；默认品类：'+((d.processes||[]).join('、')||'不限')+'）');"
    "var h=\"<div class='slot-rule' data-order='\"+o+\"' data-def='\"+att(defText)+\"'>\";"
    "h+=\"<h4><span class='rs-handle' draggable='true' title='按住拖动，调整这一格的位置'>≡</span>第 \"+o+\" 格 <span class='rs-def'>\"+esc(defText)+\"</span>\";"
    "h+=\"<button type='button' class='ghost rs-del'>删除这一格</button></h4>\";"
    "h+=\"<div class='row'><div class='field'><label>角色</label><input class='rs-role' value='\"+att(e.role||'')+\"' placeholder='\"+att(d.role||'')+\"'/></div>\";"
    "h+=\"<div class='field'><label>素材形态</label><select class='rs-kind'>\"+kindOptions(e.media_kind)+\"</select></div></div>\";"
    "h+=\"<div class='field'><label>品类白名单（逗号分隔；留空＝沿用默认）</label><input class='rs-processes' value='\"+att((e.processes||[]).join(','))+\"' placeholder='\"+att((d.processes||[]).join(','))+\"'/></div>\";"
    "h+=\"<div class='field'><label>检索关键词（逗号分隔；留空＝沿用默认）</label><input class='rs-keywords' value='\"+att((e.keywords||[]).join(','))+\"' placeholder='\"+att((d.keywords||[]).join(','))+\"'/></div>\";"
    "h+=\"<div class='field'><label>位次说明</label><input class='rs-note' value='\"+att(e.note||'')+\"' placeholder='\"+att(d.note||'')+\"'/></div></div>\";"
    "return h;}"
    "function renumberRulesSlots(){var rows=document.querySelectorAll('#rules-slots .slot-rule');"
    "for(var i=0;i<rows.length;i++){var r=rows[i];r.setAttribute('data-order',String(i+1));"
    "var h4=r.querySelector('h4');if(h4){h4.innerHTML='<span class=\"rs-handle\" draggable=\"true\" title=\"按住拖动，调整这一格的位置\">≡</span>第 '+(i+1)+' 格 <span class=\"rs-def\">'"
    "+esc(r.getAttribute('data-def')||'')+'</span><button type=\"button\" class=\"ghost rs-del\">删除这一格</button>';}}"
    "updateRulesCount();}"
    "function updateRulesCount(){var rows=document.querySelectorAll('#rules-slots .slot-rule');"
    "var el=document.getElementById('rules-count');"
    "if(el){var def=(rulesState&&rulesState.default_count)||rows.length;"
    "el.textContent='当前 '+rows.length+' 格（平台默认 '+def+' 格；增减后点保存生效）';}"
    "var add=document.getElementById('rules-add-slot');if(add){add.disabled=rows.length>=12;}}"
    "function addRulesSlot(){var rows=document.querySelectorAll('#rules-slots .slot-rule');"
    "if(rows.length>=12){return;}"
    "var host=document.getElementById('rules-slots');"
    "host.insertAdjacentHTML('beforeend',rulesSlotHtml({effective:{order:rows.length+1,role:'',"
    "processes:[],keywords:[],media_kind:'',note:''},defaults:{},is_new:true}));"
    "renumberRulesSlots();}"
    "function fillRulesForm(d){rulesState=d;rulesPlatform=d.platform.key;"
    "document.getElementById('rules-title').textContent='调整召回规则：'+d.platform.name;"
    "document.getElementById('rules-path').textContent='规则文件：'+d.path"
    "+'（只保存与默认不同的项；“恢复默认”＝删掉这个平台的改动）';"
    "var eff=d.effective;"
    "document.getElementById('rules-enabled').checked=eff.enabled!==false;"
    "document.getElementById('rules-status-text').value=eff.status||'';"
    "document.getElementById('rules-top-k').value=(eff.top_k==null?'':eff.top_k);"
    "document.getElementById('rules-cooldown').value=(eff.cooldown_days==null?'':eff.cooldown_days);"
    "document.getElementById('rules-boost').value=(eff.freshness_boost==null?'':eff.freshness_boost);"
    "document.getElementById('rules-exclude').value=(eff.exclude_categories||[]).join('，');"
    "document.getElementById('rules-terms').value=(eff.extra_terms||[]).join('，');"
    "document.getElementById('rules-slots').innerHTML=(d.slots||[]).map(rulesSlotHtml).join('');"
    "renumberRulesSlots();"
    "document.getElementById('rules-msg').textContent='';"
    "document.getElementById('rules').hidden=false;document.body.style.overflow='hidden';}"
        "document.getElementById('rules-add-slot').addEventListener('click',function(){addRulesSlot();});"
    "document.getElementById('rules-slots').addEventListener('click',function(e){"
    "var target=e.target;if(!target||!target.classList||!target.classList.contains('rs-del')){return;}"
    "var rows=document.querySelectorAll('#rules-slots .slot-rule');"
    "if(rows.length<=1){return;}"
    "var box=target.closest('.slot-rule');if(box&&box.parentNode){box.parentNode.removeChild(box);}"
    "renumberRulesSlots();});"
    "function slotRowUnder(node){while(node&&node!==document.getElementById('rules-slots')){"
    "if(node.classList&&node.classList.contains('slot-rule')){return node;}node=node.parentNode;}return null;}"
    "var dragSlot=null;"
    "document.getElementById('rules-slots').addEventListener('dragstart',function(e){"
    "var box=slotRowUnder(e.target);if(!box){return;}dragSlot=box;box.classList.add('dragging');"
    "try{e.dataTransfer.effectAllowed='move';e.dataTransfer.setData('text/plain','slot');}catch(err){}});"
    "document.getElementById('rules-slots').addEventListener('dragover',function(e){"
    "if(!dragSlot){return;}e.preventDefault();"
    "try{e.dataTransfer.dropEffect='move';}catch(err){}"
    "var box=slotRowUnder(e.target);if(!box||box===dragSlot){return;}"
    "var rect=box.getBoundingClientRect();var after=(e.clientY-rect.top)>rect.height/2;"
    "box.parentNode.insertBefore(dragSlot,after?box.nextSibling:box);});"
    "document.getElementById('rules-slots').addEventListener('drop',function(e){if(dragSlot){e.preventDefault();}});"
    "document.getElementById('rules-slots').addEventListener('dragend',function(){"
    "if(!dragSlot){return;}dragSlot.classList.remove('dragging');dragSlot=null;"
    "renumberRulesSlots();updateRulesCount();});"
    "function openRules(){var sel=document.getElementById('platform-select');var key=sel?sel.value:'';"
    "if(!key){document.getElementById('rules-status').textContent='请先选目标平台。';return;}"
    "var gen=++uiGen.rules;"
    "document.getElementById('rules-msg').textContent='读取规则…';"
    "fetch('/api/recall-rules?platform='+encodeURIComponent(key))"
    ".then(function(r){return r.json();}).then(function(d){"
    "if(gen!==uiGen.rules){return;}"
    "if(!d.ok){document.getElementById('rules-msg').textContent='读取失败：'+(d.error||'');return;}"
    "fillRulesForm(d);}).catch(function(){document.getElementById('rules-msg').textContent='读取失败，请重试。';});}"
    "function closeRules(){var box=document.getElementById('rules');if(!box||box.hidden){return;}"
    "box.hidden=true;document.body.style.overflow='';}"
    "function collectRules(){var data={};"
    "data.enabled=document.getElementById('rules-enabled').checked;"
    "data.status=document.getElementById('rules-status-text').value;"
    "data.top_k=document.getElementById('rules-top-k').value;"
    "data.cooldown_days=document.getElementById('rules-cooldown').value;"
    "data.freshness_boost=document.getElementById('rules-boost').value;"
    "data.exclude_categories=splitTerms(document.getElementById('rules-exclude').value);"
    "data.extra_terms=splitTerms(document.getElementById('rules-terms').value);"
    "data.slots={};var rows=document.querySelectorAll('#rules-slots .slot-rule');"
    "data.slot_count=rows.length;"
    "for(var i=0;i<rows.length;i++){var r=rows[i];var order=String(i+1);"
    "data.slots[order]={role:r.querySelector('.rs-role').value,"
    "processes:splitTerms(r.querySelector('.rs-processes').value),"
    "keywords:splitTerms(r.querySelector('.rs-keywords').value),"
    "media_kind:r.querySelector('.rs-kind').value,"
    "note:r.querySelector('.rs-note').value};}return data;}"
    "function saveRules(){if(!rulesPlatform){return;}var msg=document.getElementById('rules-msg');"
    "msg.textContent='保存中…';"
    "fetch('/api/recall-rules',{method:'POST',headers:{'Content-Type':'application/json'},"
    "body:JSON.stringify({platform:rulesPlatform,rules:collectRules()})})"
    ".then(function(r){return r.json();}).then(function(d){"
    "if(!d.ok){msg.textContent='保存失败：'+(d.error||'');return;}"
    "msg.textContent='已保存到 '+d.path+'（与默认相同的项不会写进去）。';"
    "refresh();updateRulesHint();}).catch(function(){msg.textContent='保存失败，请重试。';});}"
    "function resetRules(){if(!rulesPlatform){return;}var msg=document.getElementById('rules-msg');"
    "if(!confirm('恢复这个平台的默认召回规则？（会删掉这个平台的自定义项）')){return;}"
    "fetch('/api/recall-rules-reset',{method:'POST',headers:{'Content-Type':'application/json'},"
    "body:JSON.stringify({platform:rulesPlatform})})"
    ".then(function(r){return r.json();}).then(function(d){"
    "msg.textContent=d.reset?'已恢复默认。':'这个平台本来就是默认规则。';"
    "refresh();openRules();}).catch(function(){msg.textContent='恢复失败，请重试。';});}"
    "document.getElementById('rules-btn').addEventListener('click',openRules);"
    "document.getElementById('rules-close').addEventListener('click',closeRules);"
    "document.getElementById('rules').addEventListener('click',function(e){"
    "if(e.target===this){closeRules();}});"
    "document.getElementById('rules-save').addEventListener('click',saveRules);"
    "document.getElementById('rules-reset').addEventListener('click',resetRules);"
    "document.getElementById('platform-select').addEventListener('change',updateRulesHint);"
    "document.getElementById('recall').addEventListener('submit',function(e){e.preventDefault();"
    "var gen=++uiGen.recall;"
    "var f=new FormData(e.target);"
    "fetch('/api/recall',{method:'POST',headers:{'Content-Type':'application/json'},"
    "body:JSON.stringify({platform:f.get('platform'),query:f.get('query'),"
    "top_k:Number(f.get('top_k'))})})"
    ".then(function(r){return r.json();}).then(function(d){"
    # 又一次召回后，迟到的旧召回响应（以及基于旧结果的短文）都不能覆盖当前页面
    "if(gen!==uiGen.recall){return;}"
    "uiGen.caption++;"
    # 新的一次召回 = 新的一批素材，上一帖生成的短文不能顺手带到这一帖
    "lastCaption=null;"
    "var info=document.getElementById('platform-summary');"
    "if(d.platform){info.textContent=d.platform.name+' ｜ '+d.platform.priority+' ｜ 画幅 '+"
    "d.platform.aspect+' ｜ '+d.platform.shot_count+' ｜ '+d.platform.form+"
    "(d.platform.contract_note?('　'+d.platform.contract_note):'');"
    "info.className='hint'+(d.platform.contract_note?' bad':'');}else{info.textContent='';}"
    "if(d.paused){var pausedBox=document.getElementById('recall-shortfall');"
    "pausedBox.className='hint bad';"
    "pausedBox.textContent=d.message||'这个平台当前已暂停召回。';"
    "document.getElementById('recall-result').innerHTML='';"
    "lastRecall=null;renderExportButton({slots:[]});renderCaptionPanel({picks:[]});"
    "updateRulesHint();return;}"
    "if(!d.slots||!d.slots.length){document.getElementById('recall-result').innerHTML="
    "d.picks.map(function(p){return photoHtml(p);}).join('')"
    "||\"<p class='muted'>没有可召回素材（可能全部处于冷却期）。</p>\";return;}"
    "document.getElementById('recall-result').innerHTML=d.slots.map(function(s){"
    "var body=s.picks.length?(\"<div class='picks'>\"+s.picks.map(function(p){return photoHtml(p,s.order);}).join('')+\"</div>\")"
    ":(s.blocked_by_cooldown"
    "?\"<p class='muted'>这一格有符合的素材，但都在 15 天冷却期内，暂时不能用。"
    "可以先换别的图，或等冷却结束。</p>\""
    ":\"<p class='muted'>这一格还没有合适的素材，建议按这个位次补拍。</p>\");"
    # 匹配档次：让人一眼看出这张是"精准匹配"还是"放宽补位"，别把凑数的当成正牌货
    "var lv=s.level_label?(\"<p class='hint\"+(s.relaxed?' bad':'')+\"'>匹配：\""
    "+esc(s.level_label)+\"（精准候选 \"+s.matched+\" 张 / 全库 \"+s.available+\" 张）\""
    "+(s.relaxed?(\"　—— 这一格没有精准素材，这张是放宽补位，建议补拍。\"):'')+\"</p>\"):'';"
    "return \"<div class='slot'><h3>\"+esc(s.role)+\"</h3>\""
    "+(s.note?(\"<p class='muted'>\"+esc(s.note)+\"</p>\"):'')+lv+body+'</div>';}).join('');"
    "var box=document.getElementById('recall-shortfall');"
    "if(d.shortfall>0){box.className='hint bad';"
    "box.textContent='⚠ 本次只召回到 '+d.count+' / '+d.requested"
    "+' 张：素材不够（可能都在冷却期，或这个题材本来就少），建议补拍。';}"
    "else{box.className='hint ok';box.textContent='✓ 已按要求召回 '+d.count+' 张。';}"
    "lastRecall=d;renderCaptionPanel(d);renderExportButton(d);updateRulesHint();});});"
    "document.getElementById('pick-all').addEventListener('click',function(){setAllPicked(true);});"
    "document.getElementById('pick-none').addEventListener('click',function(){setAllPicked(false);});"
    # 勾选事件走委托：候选卡片是 innerHTML 动态渲染的，逐个绑定会在下一次召回后失效
    "document.getElementById('recall-result').addEventListener('change',function(e){"
    "var box=e.target;"
    "if(!box||!box.classList||!box.classList.contains('pick-box')){return;}"
    "var id=box.getAttribute('data-asset-id')||'';"
    "if(box.checked){selectedIds[id]=true;}else{delete selectedIds[id];}"
    "toggleCard(box,box.checked);syncPickState();});"
    "document.getElementById('export-btn').addEventListener('click',function(){"
    "var chosen=selectedSlots();"
    "if(!lastRecall||!lastRecall.platform||!chosen.length){return;}"
    "var btn=this;if(btn.disabled){return;}btn.disabled=true;"
    "var status=document.getElementById('export-status');"
    "status.textContent='正在导出勾选的 '+chosen.length+' 张素材，请稍等…';"
    "fetch('/api/export',{method:'POST',headers:{'Content-Type':'application/json'},"
    "body:JSON.stringify({platform:lastRecall.platform.key,slots:chosen,"
    "caption:lastCaption?Object.assign({},lastCaption,"
    "{text:document.getElementById('caption-text').value,hashtags:[],"
    "text_zh:document.getElementById('caption-zh').value}):null})})"
    ".then(function(r){return r.json();}).then(function(d){"
    "if(!d.ok){status.textContent='导出失败：'+d.error;return;}"
    "status.textContent='已导出 '+d.file_count+' 个文件到：'+d.directory"
    "+((d.used&&d.used.length)?('，'+d.used.length+' 张勾选素材进入 '+d.cooldown_days+' 天冷却'):'')"
    "+(d.missing&&d.missing.length?('（有 '+d.missing.length+' 条素材没找到文件，详见说明.txt）'):'');"
    "status.className='hint'+(d.missing&&d.missing.length?' bad':' ok');"
    # 记住这次导出的结果文案与勾选集合：之后刷新按钮/生成短文结束时都不能把它冲掉
    "exportedStatusText=status.textContent;exportedStatusClass=status.className;"
    "exportedSig=selectionSig();"
    "document.getElementById('export-open').style.display='inline-block';"
    "document.getElementById('export-open').dataset.path=d.directory;"
    "refresh();"
    "}).catch(function(){status.textContent='导出失败，请重试。';}).then(function(){btn.disabled=false;});});"
    "document.getElementById('export-open').addEventListener('click',function(){"
    "var path=this.dataset.path||'';"
    "try{navigator.clipboard.writeText(path);}catch(e){}"
    "document.getElementById('export-status').textContent='路径已复制：'+path;});"
    "function photoHtml(p,order){"
    "var pick=order?(\"<label class='pick'><input type='checkbox' class='pick-box' checked"
    " data-asset-id='\"+esc(p.asset_id)+\"'/> 选用这张</label>\"):'';"
    # 候选图也要能放大看：点缩略图开同一套预览遮罩（不改变勾选状态）
    # 视频用首帧封面（手机视频多是 HEVC，浏览器里 <video> 只有灰色底、没有画面）
    "var kind=p.is_video?'video':'image';"
    "var url=kind==='video'?('/api/asset-poster?asset_id='+encodeURIComponent(p.asset_id))"
    ":('/api/asset-thumb?asset_id='+encodeURIComponent(p.asset_id)+'&w=480');"
    "var body=kind==='video'?videoCover(p):(\"<img class='thumb' loading='lazy' alt=''"
    " src='\"+url+\"'/>\");"
    "var title=kind==='video'?'点击预览视频':'点击看原图';"
    "var thumb=\"<button type='button' class='thumb-btn' data-asset-id='\"+esc(p.asset_id)"
    "+\"' data-kind='\"+kind+\"' data-name='\"+esc(p.file_name)+\"' title='\"+title+\"'>\""
    "+body+\"</button>\";"
    "return \"<div class='asset\"+(order?' picked':'')+\"'><h3>\"+esc(p.file_name)+\"</h3>\""
    "+thumb"
    "+\"<span class='tag\"+(p.is_new?' new':'')+\"'>\"+esc(p.category)+\"</span>\""
    "+\"<p class='muted'>权重 \"+p.weight+\" ｜ 相似度 \"+p.similarity+\"</p>\""
    "+\"<p>\"+esc(p.summary)+\"</p>\"+pick+\"</div>\";}"
    "var heartbeatTimer=null;var heartbeatMisses=0;var backendGone=false;var recoverTimer=null;"
    "function backendLost(){if(backendGone){return;}backendGone=true;"
    "if(heartbeatTimer){clearInterval(heartbeatTimer);heartbeatTimer=null;}"
    "var box=document.getElementById('closed');if(box){box.hidden=false;}"
    "document.body.style.overflow='hidden';"
    "try{window.close();}catch(err){}"
    "setTimeout(function(){var b=document.getElementById('closed');if(b){b.hidden=false;}},400);"
    "startRecovery();}"
    "function startRecovery(){if(recoverTimer){return;}"
    "recoverTimer=setInterval(function(){"
    "fetch('/api/ping?_='+Date.now(),{cache:'no-store'}).then(function(r){"
    "if(!r.ok){return;}clearInterval(recoverTimer);recoverTimer=null;location.reload();"
    "}).catch(function(){});},2000);}"
    "function heartbeatOnce(){if(backendGone){return;}"
    "var ctl=null;try{ctl=new AbortController();}catch(err){ctl=null;}"
    "var timer=setTimeout(function(){if(ctl){ctl.abort();}},5000);"
    "fetch('/api/ping?_='+Date.now(),{cache:'no-store',signal:ctl?ctl.signal:undefined}).then(function(r){"
    "clearTimeout(timer);if(!r.ok){throw new Error('ping '+r.status);}heartbeatMisses=0;"
    "}).catch(function(){clearTimeout(timer);heartbeatMisses+=1;"
    "if(heartbeatMisses===1){setTimeout(heartbeatOnce,700);return;}"
    "if(heartbeatMisses>=3){backendLost();}});}"
    "function startHeartbeat(){if(heartbeatTimer){return;}"
    "heartbeatTimer=setInterval(heartbeatOnce,4000);}"
    "document.getElementById('closed-close').addEventListener('click',function(){"
    "try{window.close();}catch(err){}"
    "setTimeout(function(){location.replace('about:blank');},300);});"
    "refresh();startHeartbeat();</script></body></html>"
)


class VisionRequiredError(ValueError):
    """入库许可未满足：这张图还没有完成视觉识别。"""


def _is_within(path: Path, root: Path) -> bool:
    """路径必须落在素材根目录内——防止描述头部里的路径把请求带到库外。"""
    try:
        path.resolve().relative_to(root)
    except (ValueError, OSError):
        return False
    return True


#: 把开关写成这些值视为"关闭入库校验"
_FALSY_WORDS = frozenset({"0", "false", "no", "off", "n", "否"})


def resolve_require_vision(root: str | Path | None = None) -> bool:
    """入库是否强制要求先完成视觉识别。

    默认开启（``config.REQUIRE_VISION_BEFORE_INGEST``）；应急时可在 ``.env`` 或
    环境变量里设 ``PULSE_MEDIA_REQUIRE_VISION=0`` 关闭。
    """
    raw = os.environ.get("PULSE_MEDIA_REQUIRE_VISION")
    if raw is None and root is not None:
        raw = read_env_file(Path(root) / ".env").get("PULSE_MEDIA_REQUIRE_VISION")
    if raw is None or not str(raw).strip():
        return REQUIRE_VISION_BEFORE_INGEST
    return str(raw).strip().lower() not in _FALSY_WORDS


def _read_disk_version(project_root: Path | None) -> str:
    """读仓库 ``pyproject.toml`` 里的版本号；读不到（非源码运行）时返回空串。

    运行中的进程在 import 时就把 ``pulse.__version__`` 定格了：改完代码没重启时，
    磁盘上的版本比内存里新，页面却还是旧代码。控制台据此提示"关掉重开"，
    避免用户对着旧页面验证新修复（2026-12-14 的真实事故：1.23.37 的旧进程
    仍在 8765 上服务，用户以为 1.23.39 的修复没有生效）。
    """
    if project_root is None:
        return ""
    try:
        text = (Path(project_root) / "pyproject.toml").read_text(encoding="utf-8")
        data = tomllib.loads(text)
    except (OSError, ValueError):
        return ""
    return str(data.get("project", {}).get("version", "") or "")


class MediaConsoleApp:
    """控制台的后端用例层（可脱离 HTTP 单独测试）。"""

    def __init__(
        self,
        *,
        rag_root: str | Path,
        media_root: str | Path,
        ledger_path: str | Path,
        registry_path: str | Path | None = None,
        config: RecallConfig | None = None,
        describer: Any | None = None,
        env_root: str | Path | None = None,
        require_vision: bool | None = None,
        caption_client: Any | None = None,
        export_root: str | Path | None = None,
        rules_path: str | Path | None = None,
    ) -> None:
        self.config = config or RecallConfig()
        self.rag_root = Path(rag_root)
        self.media_root = Path(media_root)
        self.registry = MediaRegistry(registry_path or self.rag_root / DEFAULT_REGISTRY_NAME)
        self.ledger = RecallLedger(ledger_path)
        self.policy = RecallPolicy(self.ledger, self.config)
        #: 控制台是 ThreadingHTTPServer，同一个 app 会被多个请求线程同时用。
        #: 下面这几样是"读-改-写"的共享状态：素材清单缓存、品类目录、视觉识别凭据。
        #: 一把可重入锁足够——临界区都很短，只有重扫描述目录时稍长。
        self._state_lock = threading.RLock()
        # 描述器：优先视觉模型；未配置或调用失败时退回基础信息描述
        root = Path(env_root) if env_root else None
        #: 仓库根（读磁盘上的 pyproject.toml，用来发现"运行中的进程还是旧代码"）
        self.project_root = root
        #: 可选品类目录：来自 RAG 库现有目录，决定下拉框与模型的可选范围
        self._catalog: CategoryCatalog = load_categories(self.rag_root)
        #: 素材清单缓存：按 asset_id 找图（缩略图/预览/编辑）原来每次都重扫 490 个描述文件，
        #: 一次 0.7 秒；入库/编辑/删除后由 refresh_catalog() 清空。
        self._assets_cache: list[MediaAsset] | None = None
        #: 上一次扫描时描述目录的指纹（见 _catalog_signature）
        self._assets_signature: tuple[int, ...] = ()
        #: 视觉模型配置：描述生成与短文生成共用同一条通道
        self.vision_config = vision_config_from_env(root)
        #: 注入的模型客户端（测试用；为空则走真实 HTTP），短文与视频识别共用
        self.caption_client = caption_client
        self._vision_describer: VisionDescriber | None = None
        if describer is None and self.vision_config.enabled:
            self._vision_describer = VisionDescriber(
                self.vision_config, catalog=self._catalog, client=caption_client
            )
        self.describer = (
            describer
            or (
                self._vision_describer.describe
                if self._vision_describer is not None
                else build_describer(root, catalog=self._catalog, config=self.vision_config)
            )
        )
        #: 导出落地目录：默认放在素材库旁边的"Pulse导出"（老板容易找到）
        self.export_root = self._resolve_export_root(root) if export_root is None else Path(export_root)
        #: 按平台的召回规则覆盖（与导出目录同级的一份 JSON，可随时改）
        self.rules = RecallRuleStore(
            rules_path if rules_path is not None else rules_path_for(self.media_root)
        )
        # 入库许可：默认"必须先完成视觉识别"，可用环境变量临时关闭
        self.require_vision = (
            resolve_require_vision(root) if require_vision is None else require_vision
        )
        self._vision_tickets: dict[str, dict[str, Any]] = {}
        self.ingestor = MediaIngestor(
            rag_root=self.rag_root,
            media_root=self.media_root,
            registry=self.registry,
            brand=self.config.brand,
            # 换品类/删除素材时由 ingestor 自己通知冷却台账，避免同一件事两处各写一遍
            ledger=self.ledger,
        )

    def assets(self, *, fresh: bool = False) -> list[MediaAsset]:
        """素材清单（带缓存）。

        - 普通调用：直接用缓存，按 asset_id 找图从 0.7 秒降到 0 毫秒；
        - ``fresh=True``：先比目录指纹，真有新增/删除才重扫（/api/state 用）。
        """
        with self._state_lock:
            if self._assets_cache is None:
                self._assets_cache = load_catalog(
                    self.rag_root, self.registry, brand=self.config.brand
                )
                self._assets_signature = self._catalog_signature()
            elif fresh and self._catalog_signature() != self._assets_signature:
                self._assets_cache = load_catalog(
                    self.rag_root, self.registry, brand=self.config.brand
                )
                self._assets_signature = self._catalog_signature()
            return list(self._assets_cache)

    def _catalog_signature(self) -> tuple[int, ...]:
        """描述目录的指纹：目录修改时间（新增/删除文件会变），编辑内容走 refresh_catalog。"""
        marks: list[int] = []
        try:
            marks.append(self.rag_root.stat().st_mtime_ns)
            for process_dir in self.rag_root.iterdir():
                if not process_dir.is_dir():
                    continue
                marks.append(process_dir.stat().st_mtime_ns)
                for sub_dir in process_dir.iterdir():
                    if sub_dir.is_dir():
                        marks.append(sub_dir.stat().st_mtime_ns)
        except OSError:
            return ()
        return tuple(sorted(marks))

    @property
    def catalog(self) -> CategoryCatalog:
        with self._state_lock:
            return self._catalog

    def _resolve_export_root(self, root: Path | None) -> Path:
        """导出目录：优先 PULSE_EXPORT_DIR，否则放在素材库旁边的"Pulse导出"。"""
        raw = os.environ.get("PULSE_EXPORT_DIR")
        if raw is None and root is not None:
            raw = read_env_file(Path(root) / ".env").get("PULSE_EXPORT_DIR")
        if raw and str(raw).strip():
            return Path(str(raw).strip())
        return self.media_root.resolve().parent / "Pulse导出"

    def refresh_catalog(self) -> CategoryCatalog:
        """重新扫描品类目录（入库后调用，让下拉框跟上新目录）。"""
        with self._state_lock:
            self._catalog = load_categories(self.rag_root)
            self._assets_cache = None
            return self._catalog

    def state(self, *, now: datetime | None = None) -> dict[str, Any]:
        """素材清单 + 容量报告（含每张图的冷却状态）。"""
        reference = now or datetime.now(timezone.utc)
        assets = self.assets(fresh=True)
        capacity = self.policy.capacity(assets, now=reference)
        used_map = self.ledger.last_used_map(brand=self.config.brand)
        items = [
            self._asset_payload(asset, now=reference, last_used=used_map.get(asset.asset_id))
            for asset in assets
        ]
        disk_version = _read_disk_version(self.project_root)
        return {
            "brand": capacity.brand,
            # 版本号给启动器用：它据此判断"端口上那个控制台是不是同一版代码"，
            # 避免双击两次留下两个监听同一端口的旧进程（2026-09-15 的真实事故）。
            "version": __version__,
            # 磁盘上的版本（读 pyproject.toml）：与运行中版本不一致时页面提示重启
            "code_version": disk_version,
            "stale_code": bool(disk_version) and disk_version != __version__,
            "config": {
                "cooldown_days": self.config.cooldown_days,
                "capacity_red_threshold": self.config.capacity_red_threshold,
                "freshness_window_days": self.config.freshness_window_days,
                "freshness_boost": self.config.freshness_boost,
            },
            "capacity": {
                "total": capacity.total,
                "available": capacity.available,
                "cooling": capacity.cooling,
                "new": capacity.new,
                "legacy": capacity.legacy,
                "videos": capacity.videos,
                "threshold": capacity.threshold,
                "alert": capacity.alert,
            },
            "categories": self._catalog.as_payload(),
            "platforms": platform_choices(),
            "recall_rules": self.recall_rules_summary(),
            "caption_specs": [spec.as_payload() for spec in CAPTION_SPECS.values()],
            "caption_languages": [
                {"key": key, "label": label} for key, label in CAPTION_LANGUAGES.items()
            ],
            "assets": items,
        }

    def recall_rules_summary(self) -> dict[str, Any]:
        """各平台当前是否有自定义规则、是否暂停（前端只用它画"已自定义/已暂停"标记）。"""
        from pulse.services.media.platforms import PLATFORM_PROFILES

        raw = self.rules.load()["platforms"]
        return {
            profile.key: {
                "customized": profile.key in raw,
                "enabled": bool((raw.get(profile.key) or {}).get("enabled", True)),
                "status": str((raw.get(profile.key) or {}).get("status") or profile.status),
            }
            for profile in PLATFORM_PROFILES
        }

    def platform_rules(self, platform: str) -> dict[str, Any]:
        """返回某个平台的「默认口径 / 当前生效 / 文件里的覆盖项」，供编辑面板使用。"""
        profile = platform_profile(platform)
        if profile is None:
            raise ValueError(f"未知平台：{platform}")
        raw = self.rules.get(profile.key)
        rules = resolve_platform(profile, raw)
        defaults = {slot.order: slot for slot in profile.slots}
        slots = []
        for order in sorted(rules.slots):
            effective = rules.slots[order]
            default = defaults.get(order)
            slots.append(
                {
                    "effective": effective.as_payload(),
                    "defaults": {
                        "role": default.role if default is not None else "",
                        "processes": list(default.processes) if default is not None else [],
                        "keywords": list(default.keywords) if default is not None else [],
                        "media_kind": default.media_kind if default is not None else "",
                        "note": default.note if default is not None else "",
                    },
                }
            )
        return {
            "ok": True,
            "platform": profile.as_payload(),
            "effective": rules.as_payload(),
            "override": raw,
            "slots": slots,
            "count": len(slots),
            "default_count": len(profile.slots),
            "path": str(self.rules.path),
            "config": {
                "cooldown_days": self.config.cooldown_days,
                "freshness_boost": self.config.freshness_boost,
            },
        }

    def save_platform_rules(self, platform: str, payload: dict[str, Any]) -> dict[str, Any]:
        saved = self.rules.save_platform(platform, payload or {})
        profile = platform_profile(platform)
        rules = resolve_platform(profile, saved) if profile is not None else None
        return {
            "ok": True,
            "override": saved,
            "effective": rules.as_payload() if rules is not None else {},
            "path": str(self.rules.path),
        }

    def reset_platform_rules(self, platform: str) -> dict[str, Any]:
        reset = self.rules.reset_platform(platform)
        return {"ok": True, "reset": reset, "path": str(self.rules.path)}

    def upload(
        self,
        *,
        file_name: str,
        data: bytes,
        process: str,
        sub_process: str,
        keywords: tuple[str, ...] = (),
        summary: str = "",
        details: str = "",
        vision_ticket: str | None = None,
        source_type: str = SOURCE_TYPE_SELF_SHOT,
        authorization: str = "",
        uploaded_by: str = "",
        review_flags: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """上传一张实拍图并入库；未提供描述时自动生成。

        入库许可：默认要求描述来自视觉识别。页面提交的描述必须附带识别凭据，
        服务端会核对凭据与图片内容哈希是否一致；不附凭据时退回服务端自行识别。

        来源声明（``source_type``）决定许可状态；客户提供 / 图库 / 其他来源
        必须带授权依据，否则入库直接被拒（需求 FR-5）。

        画面复核标记（``review_flags``）只提示不阻断：不传时用识别结果，
        人工上传（自己写了描述）时可以手动补标记，正文按 manual 记。
        """
        generated: dict[str, Any] | None = None
        review_flags: tuple[str, ...] = tuple(
            str(flag) for flag in review_flags if str(flag).strip()
        )
        review_source = REVIEW_SOURCE_MANUAL if review_flags else REVIEW_SOURCE_NONE
        if not (summary.strip() or details.strip() or keywords):
            generated = self.describe(
                file_name=file_name, data=data, process=process, sub_process=sub_process
            )
            if self.require_vision and generated.get("source") != "vision":
                raise VisionRequiredError(
                    "视觉识别未完成，无法入库。请检查 .env 里的视觉模型配置后重试；"
                    "确需应急放行，可设置 PULSE_MEDIA_REQUIRE_VISION=0。"
                )
            summary = str(generated.get("summary") or "")
            details = str(generated.get("details") or "")
            keywords = tuple(generated.get("keywords") or ())
            review_flags = tuple(str(flag) for flag in (generated.get("review_flags") or ()))
            review_source = (
                REVIEW_SOURCE_VISION if generated.get("source") == "vision" else REVIEW_SOURCE_NONE
            )
        elif self.require_vision:
            self._assert_vision_ticket(vision_ticket, data, process=process, sub_process=sub_process)
        asset = self.ingestor.add_media(
            file_name=file_name,
            process=process,
            sub_process=sub_process,
            data=data,
            keywords=keywords,
            summary=summary,
            details=details,
            source_type=source_type,
            authorization=authorization,
            uploaded_by=uploaded_by,
            review_flags=review_flags,
            review_source=review_source,
        )
        self.refresh_catalog()
        warnings = list(generated.get("warnings") or []) if generated else []
        # 复核提示是**软提示**：照常入库，只把"发布前要人确认的点"说清楚
        for flag in asset.review_flags:
            hint = REVIEW_HINTS.get(flag, "")
            if hint:
                warnings.append(f"复核提示 · {REVIEW_LABELS.get(flag, flag)}：{hint}")
        return {
            "ok": True,
            "asset_id": asset.asset_id,
            "file_name": asset.file_name,
            "category": asset.category,
            "source_type": asset.source_type,
            "license_status": asset.license_status,
            "review_flags": list(asset.review_flags),
            "review_labels": [REVIEW_LABELS.get(flag, flag) for flag in asset.review_flags],
            "review_source": asset.review_source,
            "description_source": generated.get("source") if generated else "manual",
            "warnings": warnings,
        }

    # ---------- 入库许可 ----------
    def _content_hash(self, data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    def _issue_vision_ticket(
        self, *, file_name: str, data: bytes, process: str, sub_process: str
    ) -> str:
        """识别成功后签发一次性凭据，供随后的入库请求证明"这张图已识别"。"""
        with self._state_lock:
            self._purge_expired_tickets()
            token = secrets.token_urlsafe(24)
            self._vision_tickets[token] = {
                "content_hash": self._content_hash(data),
                "file_name": file_name,
                "process": process,
                "sub_process": sub_process,
                "issued_at": datetime.now(timezone.utc),
            }
            return token

    def _purge_expired_tickets(self) -> None:
        """清掉过期的识别凭据；自带锁，可被任意请求线程调用。"""
        with self._state_lock:
            now = datetime.now(timezone.utc)
            expired = [
                token
                for token, record in self._vision_tickets.items()
                if (now - record["issued_at"]).total_seconds() > VISION_TICKET_TTL_SECONDS
            ]
            for token in expired:
                self._vision_tickets.pop(token, None)

    def _assert_vision_ticket(
        self, ticket: str | None, data: bytes, *, process: str, sub_process: str
    ) -> None:
        key = (ticket or "").strip()
        with self._state_lock:
            record = self._vision_tickets.get(key)
            if record is None:
                raise VisionRequiredError(
                    "这张图还没有完成视觉识别，不能入库。请等页面识别成功、"
                    "「上传并入库」按钮变亮后再提交。"
                )
            if (datetime.now(timezone.utc) - record["issued_at"]).total_seconds() > VISION_TICKET_TTL_SECONDS:
                self._vision_tickets.pop(key, None)
                raise VisionRequiredError("识别凭据已过期，请重新选择图片完成识别。")
        if record["content_hash"] != self._content_hash(data):
            raise VisionRequiredError(
                "识别凭据与当前图片不一致（图片内容已变），请重新选择图片完成识别。"
            )

    def describe(
        self, *, file_name: str, data: bytes, process: str, sub_process: str
    ) -> dict[str, Any]:
        """自动生成素材描述：视觉模型优先，未配置或失败时退回基础信息。

        图片直接送模型；**视频接口不支持**（实测 ``input_video`` 被拒），
        所以先用 ffmpeg 抽成若干静帧、再当"一段连续画面"送过去。

        只有视觉识别成功（``source == "vision"``）才签发入库许可凭据。
        """
        video = is_video_name(file_name)
        frames: list[bytes] = []
        video_note = ""
        # 先查重再识别：重复内容在入库时也会被拒，但那时识别费已经花掉了。
        # 这条检查不调用模型，因此命中时零成本。
        duplicate = self.find_duplicate(
            content_hash=hashlib.sha256(data).hexdigest(), size=len(data)
        )
        if duplicate is not None:
            return {
                "ok": True,
                "duplicate": True,
                "existing": duplicate,
                "message": _duplicate_message(duplicate),
                "summary": "",
                "details": "",
                "keywords": [],
                "source": "duplicate",
                "warnings": (),
                "review_flags": [],
                "review_labels": [],
                "review_hints": [],
                "process": "",
                "sub_process": "",
                "category_source": "none",
                "vision_required": self.require_vision,
                "vision_error": "",
                "vision_usage": "",
                "vision_ticket": "",
            }
        try:
            if video:
                frames, info = extract_frames_from_bytes(
                    data,
                    file_name,
                    count=self.vision_config.video_frames,
                    width=self.vision_config.video_frame_width,
                )
                if info is not None:
                    video_note = (
                        f"视频时长约 {info.duration_s:.1f} 秒，原始分辨率 {info.size_text}，"
                        f"已抽 {len(frames)} 帧送识别。"
                    )
                frames_describer = self._vision_describer or VisionDescriber(
                    self.vision_config, catalog=self._catalog, client=self.caption_client
                )
                description = frames_describer.describe_frames(
                    frames,
                    file_name=file_name,
                    process=process,
                    sub_process=sub_process,
                    duration_s=info.duration_s if info else 0.0,
                    size_text=info.size_text if info else "",
                )
                vision_note = frames_describer.usage_text()
            else:
                description = self.describer(
                    data, file_name=file_name, process=process, sub_process=sub_process
                )
                vision_note = (
                    self._vision_describer.usage_text()
                    if self._vision_describer is not None
                    else ""
                )
            vision_error = ""
        except Exception as exc:  # 网络 / 额度 / 解析失败都不应阻断入库
            description = replace(
                heuristic_describe(
                    frames[0] if frames else data,
                    file_name=file_name,
                    process=process,
                    sub_process=sub_process,
                ),
                warnings=(
                    f"视觉模型调用失败，已退回基础信息描述：{exc}",
                    "画面内容待人工补充。",
                ),
            )
            vision_error = str(exc)
            vision_note = ""
        if video_note:
            description = replace(
                description, warnings=tuple(description.warnings) + (video_note,)
            )
        vision_ok = description.source == "vision"
        if not vision_ok and not vision_error and not self.vision_config.enabled:
            vision_error = "未配置 PULSE_VISION_API_KEY（见仓库根 .env）"
        # 品类：模型/描述器给了就用，没给则按识别出的关键词兜底，
        # 再不行——保留调用方已经选好的品类，最后才留空交给人工。
        resolved_process = (description.process or "").strip()
        resolved_sub = (description.sub_process or "").strip()
        category_source = description.category_source or ""
        if not resolved_process:
            resolved_process, resolved_sub, category_source = resolve_category(
                "",
                "",
                text=f"{description.summary} {description.details}",
                keywords=description.keywords,
                catalog=self._catalog,
            )
        if category_source in ("", "none") and self._catalog.has(process, sub_process):
            resolved_process, resolved_sub, category_source = process, sub_process, "manual"
        elif not self._catalog and not resolved_process and process:
            # 库还是空的（没有任何既有品类）时不设限，采信调用方的选择
            resolved_process, resolved_sub, category_source = process, sub_process, "manual"
        return {
            "ok": True,
            "summary": description.summary,
            "details": description.details,
            "keywords": list(description.keywords),
            "source": description.source,
            "warnings": list(description.warnings),
            "review_flags": list(description.review_flags),
            "review_labels": [REVIEW_LABELS.get(key, key) for key in description.review_flags],
            "review_hints": [REVIEW_HINTS.get(key, "") for key in description.review_flags],
            "process": resolved_process,
            "sub_process": resolved_sub,
            "category_source": category_source,
            "vision_required": self.require_vision,
            "duplicate": False,
            # 视觉识别失败时把**真实原因**带出去：只报"请检查 .env"会把人带偏
            "vision_error": vision_error,
            # 本次识别用掉多少 token（含思考），让成本可见
            "vision_usage": vision_note,
            "vision_ticket": (
                self._issue_vision_ticket(
                    file_name=file_name, data=data, process=process, sub_process=sub_process
                )
                if vision_ok
                else ""
            ),
        }

    def mark_used(self, *, asset_id: str, content_id: str | None = None) -> dict[str, Any]:
        """标记素材已实际进入内容 / 发布（触发冷却）。"""
        inserted = self.ledger.mark_used(
            asset_id, brand=self.config.brand, content_id=content_id, event="used"
        )
        return {
            "ok": True,
            "duplicate": not inserted,
            "asset_id": asset_id,
            "cooldown_days": self.config.cooldown_days,
        }

    def mark_exported_used(
        self, asset_ids: tuple[str, ...], *, content_id: str
    ) -> list[str]:
        """把"真的进了导出包"的素材记入台账（触发冷却），返回本次新计入的素材 ID。

        导出即视为这一帖进入发布（媒体库契约 §2.1），所以导出后不需要再人工点
        "标记已用于内容"。没复制成功的素材不会出现在 ``asset_ids`` 里，不会被误计。
        """
        marked: list[str] = []
        for asset_id in asset_ids:
            if self.ledger.mark_used(
                asset_id, brand=self.config.brand, content_id=content_id, event="used"
            ):
                marked.append(asset_id)
        return marked

    @staticmethod
    def _pick_payload(pick: Any) -> dict[str, Any]:
        return {
            "asset_id": pick.asset_id,
            "file_name": pick.file_name,
            "category": pick.category,
            "summary": pick.summary,
            "similarity": pick.similarity,
            "weight": pick.weight,
            "is_new": pick.is_new,
            "is_video": str(pick.file_name).lower().endswith(
                (".mp4", ".mov", ".avi", ".mkv", ".webm")
            ),
        }

    def recall(
        self,
        *,
        query: str = "",
        top_k: int | None = None,
        platform: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """按策略召回。

        指定 ``platform`` 时按该平台报告里要求的**画面位次**逐格挑图：
        每个位次一个候选池（顶层品类 + 关键词筛选），再走统一的
        冷却过滤 + 新图加权 + 加权随机采样。某个位次没有合适素材时
        返回空 picks，页面会提示"这一格需要补拍"。

        不指定平台时退回原来的关键词召回（控制台用关键词相似度替代向量检索）。
        """
        assets = self.assets()
        extra_terms = tuple(term for term in query.replace(",", " ").split() if term)
        profile = platform_profile(platform)
        if profile is None:
            candidates = [
                MediaCandidate(
                    asset=asset, similarity=RecallPolicy.keyword_similarity(query, asset)
                )
                for asset in assets
            ]
            picks = self.policy.recall(candidates, top_k=top_k, now=now)
            return {
                "query": query,
                "platform": None,
                "slots": [],
                "count": len(picks),
                "picks": [self._pick_payload(pick) for pick in picks],
            }

        limit = top_k or 1
        # 平台级规则覆盖：暂停 / 排除品类 / 补充关键词 / 条数 / 冷却 / 新图加权
        rules = resolve_platform(profile, self.rules.get(profile.key))
        if not rules.enabled:
            status = rules.status or profile.status
            return {
                "query": query,
                "platform": {**profile.as_payload(), "status": status, "status_label": status, "enabled": False},
                "paused": True,
                "message": f"「{profile.name}」当前已暂停召回：{status or '暂时不用这个平台'}。要恢复请点「调整召回规则」。",
                "slots": [],
                "count": 0,
                "requested": 0,
                "shortfall": 0,
                "picks": [],
            }
        if rules.exclude_categories:
            excluded = {name.strip() for name in rules.exclude_categories if name.strip()}
            assets = [
                asset
                for asset in assets
                if asset.process not in excluded
                and f"{asset.process}/{asset.sub_process}" not in excluded
                and asset.file_name not in excluded
            ]
        if rules.extra_terms:
            extra_terms = extra_terms + rules.extra_terms
        profile = apply_profile(profile, rules)
        limit = top_k or rules.top_k or 1
        # 先按档位分批、再轮询各个位次：这样"精准档"对所有位次都先跑一遍，
        # 不会出现靠前的位次用放宽档把靠后位次唯一匹配的那张图抢走。
        pools_by_order = {
            slot.order: slot_pools(slot, assets, extra_terms=extra_terms)
            for slot in profile.slots
        }
        picks_by_order: dict[int, list[Any]] = {slot.order: [] for slot in profile.slots}
        levels_by_order: dict[int, list[str]] = {slot.order: [] for slot in profile.slots}
        used_ids: set[str] = set()

        level_names = [level for level, _pool in pools_by_order[profile.slots[0].order]]
        for level in level_names:
            for slot in profile.slots:
                picked = picks_by_order[slot.order]
                if len(picked) >= limit:
                    continue
                pool = next(
                    (items for key, items in pools_by_order[slot.order] if key == level), []
                )
                fresh = [
                    (score, asset) for score, asset in pool if asset.asset_id not in used_ids
                ]
                if not fresh:
                    continue
                got = self.policy.recall(
                    [MediaCandidate(asset=asset, similarity=score) for score, asset in fresh],
                    top_k=limit - len(picked),
                    now=now,
                    cooldown_days=rules.cooldown_days,
                    freshness_boost=rules.freshness_boost,
                )
                if got:
                    picked.extend(got)
                    levels_by_order[slot.order].append(level)
                    used_ids.update(pick.asset_id for pick in got)

        slots: list[dict[str, Any]] = []
        flat: list[dict[str, Any]] = []
        for slot in profile.slots:
            picks = picks_by_order[slot.order]
            levels = levels_by_order[slot.order]
            pools = pools_by_order[slot.order]
            payloads = [self._pick_payload(pick) for pick in picks]
            weakest = weakest_level(levels)
            strict_size = len(pools[0][1]) if pools else 0
            widest = max((len(pool) for _level, pool in pools), default=0)
            slots.append(
                {
                    "order": slot.order,
                    "role": slot.role,
                    "note": slot.note,
                    "media_kind": slot.media_kind,
                    # 严格池有多少候选（原来的 matched 口径），便于判断"是素材真的没有"
                    "matched": strict_size,
                    "available": widest,
                    "level": weakest,
                    "level_label": level_label(weakest),
                    "relaxed": weakest in RELAXED_LEVELS,
                    "picks": payloads,
                    # 一张都没出但候选池不空：说明是全在冷却期（或已被同帖别的位次占用）
                    "blocked_by_cooldown": widest > 0 and not picks,
                }
            )
            flat.extend(payloads)
        status = rules.status or profile.status
        return {
            "query": query,
            "platform": {
                **profile.as_payload(),
                "status": status,
                "status_label": status,
                "enabled": True,
                "customized": bool(self.rules.get(profile.key)),
            },
            "slots": slots,
            "count": len(flat),
            "requested": limit * len(profile.slots),
            "shortfall": max(0, limit * len(profile.slots) - len(flat)),
            "picks": flat,
        }

    # ---------- 预览与短文 ----------
    def find_duplicate(self, *, content_hash: str, size: int | None = None) -> dict[str, Any] | None:
        """查这份内容是否已经在库里（登记表 + 既有素材目录）。

        **先查重再识别**：重复文件本来会在入库时才被拒，但那时识别费已经花掉了。
        为了不每次都把 1.3 GB 素材库重算一遍哈希，先用**字节数**过滤——
        stat 几百个文件只要几毫秒，只有尺寸相同的极少数文件才需要真算哈希，
        因此这是"精确且几乎零成本"的查重。
        """
        digest = (content_hash or "").strip().lower()
        if not digest:
            return None
        entry = self.registry.find_by_hash(digest)
        if entry:
            return {
                "where": "registry",
                "asset_id": str(entry.get("asset_id") or ""),
                "file_name": str(entry.get("file_name") or ""),
                "category": "/".join(
                    part
                    for part in (str(entry.get("process") or ""), str(entry.get("sub_process") or ""))
                    if part
                ),
                "path": str(entry.get("source_path") or ""),
            }
        root = self.media_root
        if not root.is_dir():
            return None
        for path in _iter_media_files(root):
            try:
                if size is not None and path.stat().st_size != size:
                    continue
                if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                    continue
            except OSError:
                continue
            try:
                relative = path.relative_to(root)
            except ValueError:
                relative = path
            parts = relative.parts
            return {
                "where": "library",
                "asset_id": "",
                "file_name": path.name,
                "category": "/".join(parts[:-1]),
                "path": str(path),
            }
        return None

    def precheck(self, *, content_hash: str, size: int | None = None) -> dict[str, Any]:
        """给页面用的"上传前查重"：命中就不必上传、更不必识别。"""
        found = self.find_duplicate(content_hash=content_hash, size=size)
        if found is None:
            return {"ok": True, "duplicate": False}
        return {
            "ok": True,
            "duplicate": True,
            "existing": found,
            "message": _duplicate_message(found),
        }

    def asset_by_id(self, asset_id: str) -> MediaAsset | None:
        target = (asset_id or "").strip()
        if not target:
            return None
        for asset in self.assets():
            if asset.asset_id == target:
                return asset
        return None

    # ---------- 改 / 查 / 删（素材清单的增删改查，新增走 upload） ----------

    def asset_detail(self, *, asset_id: str) -> dict[str, Any]:
        """单张素材的完整信息（编辑面板用：含描述正文细节）。"""
        asset = self.asset_by_id(asset_id)
        if asset is None:
            raise ValueError("素材不存在或已删除")
        description_path = Path(asset.description_path)
        header, body = parse_front_matter(description_path.read_text(encoding="utf-8"))
        return {
            "ok": True,
            "asset": self._asset_payload(asset),
            "details": description_details(body),
            "source_path": str(header.get("source_path") or asset.source_path),
            "description_path": asset.description_path,
        }

    def update_asset(
        self,
        *,
        asset_id: str,
        summary: str | None = None,
        details: str | None = None,
        keywords: list[str] | tuple[str, ...] | None = None,
        process: str | None = None,
        sub_process: str | None = None,
    ) -> dict[str, Any]:
        """编辑素材：描述三项可改，品类/子类可移动（移动会同步换 asset_id）。"""
        asset = self.asset_by_id(asset_id)
        if asset is None:
            raise ValueError("素材不存在或已删除")
        target_process = (process if process is not None else asset.process).strip()
        target_sub = (sub_process if sub_process is not None else asset.sub_process).strip()
        if (target_process, target_sub) != (asset.process, asset.sub_process):
            # 换品类会换 asset_id；冷却台账的改挂由 ingestor 内部完成（见 move_asset）
            asset = self.ingestor.move_asset(
                asset, process=target_process, sub_process=target_sub
            )
        keyword_tuple: tuple[str, ...] | None = None
        if keywords is not None:
            items = (
                re.split(r"[,，]", keywords) if isinstance(keywords, str) else list(keywords)
            )
            keyword_tuple = tuple(str(item).strip() for item in items if str(item).strip())
        asset = self.ingestor.update_description(
            asset, summary=summary, details=details, keywords=keyword_tuple
        )
        self.refresh_catalog()
        return {"ok": True, "asset": self._asset_payload(asset)}

    def delete_asset(self, *, asset_id: str) -> dict[str, Any]:
        """删除素材：图片与描述进 Pulse回收站，登记表与冷却记录一并清理。"""
        asset = self.asset_by_id(asset_id)
        if asset is None:
            raise ValueError("素材不存在或已删除")
        # 冷却记录的清理由 ingestor 内部完成（见 delete_asset）
        trash = self.ingestor.delete_asset(asset)
        self.refresh_catalog()
        return {
            "ok": True,
            "asset_id": asset.asset_id,
            "file_name": asset.file_name,
            "trash_dir": str(trash),
        }

    def _asset_payload(
        self,
        asset: MediaAsset,
        *,
        now: datetime | None = None,
        last_used: datetime | None | object = _UNSET,
    ) -> dict[str, Any]:
        """清单里一张素材的展示字段（state / 编辑接口共用一套）。"""
        reference = now or datetime.now(timezone.utc)
        if last_used is _UNSET:
            remaining = self.policy.cooldown_remaining(asset, now=reference)
        else:
            remaining = self.policy.cooldown_left(last_used, now=reference)
        days_left = 0
        if remaining.total_seconds() > 0:
            days_left = max(1, remaining.days + (1 if remaining.seconds else 0))
            status, label = "cooling", f"冷却中 · 剩 {days_left} 天"
        elif asset.is_legacy:
            status, label = "legacy", "可用（老图）"
        else:
            status, label = "new", "可用（新图，优先召回）"
        return {
            "asset_id": asset.asset_id,
            "file_name": asset.file_name,
            "category": asset.category,
            "process": asset.process,
            "sub_process": asset.sub_process,
            "summary": asset.summary,
            "keywords": list(asset.keywords),
            "status": status,
            "status_label": label,
            "is_new": not asset.is_legacy,
            "added_at": asset.added_at.isoformat() if asset.added_at else None,
            "cooldown_days_left": days_left,
            # 版权溯源：老素材（入库时没有这套登记）license_recorded=False，
            # 页面据此标"来源未登记"，提示补登记，而不是假装它有授权
            "source_type": asset.source_type,
            "license_status": asset.license_status,
            "license_recorded": asset.license_recorded,
            "authorization": asset.authorization,
            "uploaded_by": asset.uploaded_by,
            "shooting_time": asset.shooting_time,
            "metadata_stripped": asset.metadata_stripped,
            # 画面复核标记：只是提示（他人商标/客户文件/防护缺失），不阻断入库
            "review_flags": list(asset.review_flags),
            "review_labels": [REVIEW_LABELS.get(flag, flag) for flag in asset.review_flags],
            "review_source": asset.review_source,
            "review_blocking": [
            flag for flag in asset.review_flags if flag in {"customer_doc", "safety_issue"}
        ],
        }

    def vision_check(self) -> dict[str, Any]:
        """视觉模型自检：把"到底哪一步不行"讲清楚，不用去翻 .env 猜。"""
        from pulse.services.media.describe import probe_vision

        config = self.vision_config
        result = probe_vision(config, client=self.caption_client)
        return {
            "ok": bool(result.get("ok")),
            "stage": result.get("stage", ""),
            "message": result.get("message", ""),
            "hint": result.get("hint", ""),
            "endpoint": config.endpoint,
            "model": config.model,
            "session": config.session,
            "timeout_s": config.timeout_s,
            "key_configured": config.enabled,
            # 自检只证明"能识图"，不消耗素材台账
            "detail": {
                "base_url": config.base_url,
                "api_style": config.api_style,
                "max_output_tokens": config.max_output_tokens,
                "caption_max_tokens": config.caption_max_tokens,
                "export_root": str(self.export_root),
            },
        }

    def media_path(self, asset: MediaAsset) -> Path | None:
        """定位素材文件。

        描述头部里的 ``source_path`` 写的是**别的机器上的绝对路径**（`D:/菲美得/…`），
        不能直接用。可靠做法是从描述文件的相对路径推出素材目录，再按文件名找。
        """
        try:
            root = self.media_root.resolve()
            relative = Path(asset.description_path).resolve().relative_to(self.rag_root.resolve())
        except (ValueError, OSError):
            return None
        folder = root / relative.parent
        name = Path(str(asset.file_name).replace("\\", "/")).name  # 防路径穿越
        if not name:
            return None
        candidate = folder / name
        if candidate.is_file() and _is_within(candidate, root):
            return candidate
        # 描述里的文件名可能与实际文件不同（例如少了扩展名）
        for path in sorted(folder.glob(f"{glob.escape(Path(name).stem)}.*")):
            if path.is_file() and _is_within(path, root):
                return path
        return None

    def caption(
        self,
        *,
        platform: str,
        asset_ids: tuple[str, ...] | list[str] = (),
        extra_note: str = "",
        language: str = "",
        bilingual: bool = False,
        pair: tuple[str, ...] | list[str] = (),
    ) -> dict[str, Any]:
        """按平台模式生成短文。

        不指定素材时，用该平台当前召回出来的图（每个位次一张）。
        ``language`` 为空则跟随平台默认（LinkedIn/Facebook/TikTok 英语、VK 俄语）。
        ``bilingual`` 为真时生成双语帖（同一帖两段，标签只一次）；
        ``pair`` 可指定两段语言，如 ``("en", "ru")``，不传则按中英。
        """
        spec = caption_spec(platform)
        if spec is None:
            raise ValueError(
                f"不支持的平台：{platform!r}（可选：{', '.join(CAPTION_SPECS)}）"
            )
        catalog = {asset.asset_id: asset for asset in self.assets()}
        picked = [catalog[item] for item in asset_ids if item in catalog]
        if not picked:
            recalled = self.recall(platform=platform, top_k=1)
            picked = [
                catalog[item["asset_id"]]
                for item in recalled["picks"]
                if item["asset_id"] in catalog
            ]
        if not picked:
            raise ValueError("这个平台当前没有可用素材，先召回或补拍后再生成短文。")

        result = generate_caption(
            self.vision_config,
            platform=platform,
            materials=picked,
            client=self.caption_client,
            extra_note=extra_note,
            language=(language or "").strip().lower() or None,
            bilingual=bool(bilingual),
            pair=(
                (str(pair[0]), str(pair[1]))
                if isinstance(pair, (tuple, list)) and len(pair) == 2
                else None
            ),
        )
        return {
            "ok": True,
            "platform_name": spec.name,
            "spec": spec.as_payload(),
            "material_count": len(picked),
            **result.as_payload(),
        }

    def export(
        self,
        *,
        platform: str,
        slots: tuple[dict[str, Any], ...] | list[dict[str, Any]] = (),
        caption: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """把召回结果导出成素材包（原图按位次顺序 + 说明 + 文案）。

        由页面把**当前显示出来的**位次与素材原样回传，保证"所见即所得"——
        导出时重跑一次召回会因加权随机而挑出别的图。
        """
        profile = platform_profile(platform)
        spec = caption_spec(platform)
        if profile is None or spec is None:
            raise ValueError(f"不支持的平台：{platform!r}")

        catalog = {asset.asset_id: asset for asset in self.assets()}
        roles = {slot.order: slot for slot in profile.slots}
        entries: list[ExportEntry] = []
        for index, item in enumerate(slots, start=1):
            order = int(item.get("order") or index)
            slot = roles.get(order)
            role = str(item.get("role") or (slot.role if slot else ""))
            asset = catalog.get(str(item.get("asset_id") or ""))
            entries.append(
                ExportEntry(
                    order=order,
                    role=role,
                    file_name=asset.file_name if asset else str(item.get("file_name") or "未知"),
                    category=asset.category if asset else "",
                    summary=asset.summary if asset else "",
                    note=slot.note if slot else "",
                    source=self.media_path(asset) if asset else None,
                    asset_id=asset.asset_id if asset else None,
                )
            )
        if not entries:
            raise ValueError("没有可导出的素材，请先执行召回。")

        summary = (
            f"平台：{profile.name}（{profile.priority}）"
            f"｜画幅 {profile.aspect}｜{profile.shot_count}｜{profile.form}"
            f"｜文案结构：{spec.structure_text}"
        )
        result = export_entries(
            root=self.export_root,
            label=profile.name,
            entries=entries,
            caption=caption,
            spec_summary=summary,
        )
        payload = result.as_payload()
        payload["label"] = profile.name
        # 导出 = 这一帖的素材已定稿、交给人工发布，按契约 §2.1 属于"实际进入发布"，
        # 因此在这里写台账。content_id 用导出目录名：同一次导出重复调用不会重复消耗冷却。
        payload["used"] = self.mark_exported_used(
            result.used_asset_ids, content_id=result.directory.name
        )
        payload["cooldown_days"] = self.config.cooldown_days
        return {"ok": True, **payload}


#: 查重时遍历的素材后缀（与入库白名单一致）
_MEDIA_SUFFIXES = frozenset(
    {
        ".jpg", ".jpeg", ".png", ".webp", ".bmp", ".psd", ".psb",
        ".mp4", ".mov", ".avi", ".mkv", ".webm",
    }
)


def _iter_media_files(root: Path):
    """遍历素材目录里的媒体文件（跳过隐藏目录与导出目录）。"""
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in _MEDIA_SUFFIXES:
            continue
        if any(part.startswith((".", "_")) for part in path.relative_to(root).parts[:-1]):
            continue
        yield path


def _duplicate_message(found: dict[str, Any]) -> str:
    """把"这份内容已经在库里"说清楚，并说明为什么没花钱去识别。"""
    name = found.get("file_name") or "（未知文件）"
    category = found.get("category") or "（未知品类）"
    where = "已入库的素材" if found.get("where") == "registry" else "既有素材库"
    return (
        f"这份内容已经存在于{where}：{name}（{category}）。"
        "已跳过识别，没有产生任何模型费用。"
    )


def _content_type_for(path: Path) -> str:
    suffix = path.suffix.lower()
    return {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".bmp": "image/bmp",
        ".gif": "image/gif",
        # PSD 预览时已经转成 PNG（见 _preview_payload），这里只是兜底
        ".psd": "image/png",
        ".psb": "image/png",
        ".mp4": "video/mp4",
        ".mov": "video/quicktime",
        ".avi": "video/x-msvideo",
        ".mkv": "video/x-matroska",
        ".webm": "video/webm",
    }.get(suffix, "application/octet-stream")


def _preview_payload(path: Path) -> tuple[bytes, str]:
    """预览用字节流。

    浏览器不认识 Photoshop 文档，所以 ``.psd`` / ``.psb`` 先解出合并图再转 PNG；
    其它格式原样回传（零修饰，字节级）。转换只做解码 + 必要的降采样。
    """
    data = path.read_bytes()
    if path.suffix.lower() in PSD_SUFFIXES:
        return psd_to_png(data, max_side=PSD_PREVIEW_MAX_SIDE), "image/png"
    return data, _content_type_for(path)


def _disposition_value(disposition: str, key: str) -> str:
    marker = f'{key}="'
    start = disposition.find(marker)
    if start < 0:
        return ""
    start += len(marker)
    end = disposition.find('"', start)
    return disposition[start:end] if end > start else ""


def parse_multipart(
    body: bytes, boundary: str
) -> tuple[dict[str, str], dict[str, tuple[str, bytes]]]:
    """解析 multipart/form-data（标准库实现，不依赖 cgi 与三方库）。"""
    fields: dict[str, str] = {}
    files: dict[str, tuple[str, bytes]] = {}
    delimiter = ("--" + boundary).encode("utf-8")
    for chunk in body.split(delimiter):
        chunk = chunk.strip(b"\r\n")
        if not chunk or chunk == b"--":
            continue
        header_blob, separator, raw = chunk.partition(b"\r\n\r\n")
        if not separator:
            continue
        if raw.endswith(b"\r\n"):
            raw = raw[:-2]
        headers: dict[str, str] = {}
        for line in header_blob.decode("utf-8", "replace").splitlines():
            key, _, value = line.partition(":")
            headers[key.strip().lower()] = value.strip()
        name = _disposition_value(headers.get("content-disposition", ""), "name")
        if not name:
            continue
        file_name = _disposition_value(headers.get("content-disposition", ""), "filename")
        if file_name:
            files[name] = (file_name, raw)
        else:
            fields[name] = raw.decode("utf-8", "replace")
    return fields, files


class _Handler(ApiRouteMixin, BaseHTTPRequestHandler):
    app: MediaConsoleApp
    #: 内容流水线控制台（审批台）：把契约 §7 的 11 个端点暴露在同一进程的 /api/v1/*
    pipeline: Any = None
    server_version = "PulseMediaConsole/1.0"
    #: 响应头很多是分多次 send_header 写出去的；默认无缓冲 + 不关 Nagle，
    #: Windows 上每个请求会被延迟确认拖到 0.2～0.7 秒。缓冲整包并关掉 Nagle 后是毫秒级。
    wbufsize = -1
    disable_nagle_algorithm = True

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - 标准库签名
        """静默访问日志。"""

    # ---- 请求入口：Host/Origin 守卫 + 兜底异常 ----
    #
    # 控制台没有登录：任何能访问到这个端口的网页都能读素材清单、写素材、删素材。
    # 因此必须挡两类浏览器侧攻击：
    #   1. DNS 重绑定——evil.example 解析到 127.0.0.1，用 Host: evil.example 读本地服务；
    #   2. 跨站请求——别的站点用表单/fetch 直接 POST 过来（无 Origin 校验时代码会照做）。
    def _guard(self, *, mutate: bool) -> bool:
        """通过返回 True；被拒绝时已经写好 403。"""
        if not self.host_allowed():
            self._reject("只接受本机地址访问（Host 头不是回环名或本机 IP）")
            return False
        if mutate and not self.origin_allowed():
            self._reject("拒绝跨站请求（Origin 与 Host 不一致）")
            return False
        return True

    def _reject(self, message: str, *, status: int = 403) -> None:
        """回一个错误响应并**关掉这条连接**。

        关连接前把客户端已经发来的 body 尽力读掉：socket 里留着未读数据就 close，
        Windows 会直接发 RST，客户端看到的不是 403 而是 WinError 10053（响应被丢掉）。
        只读一小段、且带短超时——对方声明了 256 MB 却只发了几字节时不能干等；
        ``_MAX_DRAIN_BYTES`` 之外的数据不再读（那正是要防的事）。
        """
        length = int(self.headers.get("Content-Length") or 0)
        if length > 0:
            sock = getattr(self, "connection", None)
            previous_timeout: float | None = None
            if sock is not None:
                try:
                    previous_timeout = sock.gettimeout()
                    sock.settimeout(_DRAIN_TIMEOUT)
                except OSError:
                    sock = None
            try:
                self.rfile.read(min(length, _MAX_DRAIN_BYTES))
            except (OSError, TimeoutError):
                pass
            finally:
                if sock is not None and previous_timeout is not None:
                    try:
                        sock.settimeout(previous_timeout)
                    except OSError:
                        pass
        self.close_connection = True
        try:
            self._send_json({"ok": False, "error": message}, status=status)
        except OSError:
            pass

    def _run_guarded(self, handler: Any) -> None:
        """跑一次请求；客户端断开静默忽略，其余未捕获异常回 500 而不是直接断连。"""
        try:
            handler()
        except OSError as exc:
            if not _is_client_disconnect(exc):
                raise
        except Exception as exc:  # noqa: BLE001 - 兜底：不能把连接丢在半路
            try:
                self._send_json(
                    {"ok": False, "error": f"服务内部错误：{type(exc).__name__}"},
                    status=500,
                )
            except OSError:
                pass

    def do_GET(self) -> None:  # noqa: N802 - 标准库命名
        if not self._guard(mutate=False):
            return
        self._run_guarded(self._handle_get)

    def do_POST(self) -> None:  # noqa: N802 - 标准库命名
        if not self._guard(mutate=True):
            return
        self._run_guarded(self._handle_post)

    def do_PATCH(self) -> None:  # noqa: N802 - 标准库命名
        """审批与排期改动用 PATCH（契约 §7）；本进程直接转给接口层。"""
        if not self._guard(mutate=True):
            return
        self._run_guarded(self._handle_patch)

    def do_DELETE(self) -> None:  # noqa: N802 - 标准库命名
        """凭据吊销用 DELETE（契约 §7）。"""
        if not self._guard(mutate=True):
            return
        self._run_guarded(self._handle_delete)

    def _handle_get(self) -> None:
        if self.try_handle_pipeline_api("GET"):
            return
        parsed = urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            self._send_bytes(
                PAGE_HTML.encode("utf-8"),
                "text/html; charset=utf-8",
                extra_headers={"Cache-Control": "no-store"},
            )
        elif path == "/pipeline":
            self._send_bytes(self._pipeline_console().page().encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/api/pipeline/state":
            self._send_json(self._pipeline_console().state())
        elif path == "/api/ping":
            self._send_bytes(
                json.dumps({"ok": True, "service": "pulse-console"}).encode("utf-8"),
                "application/json; charset=utf-8",
                extra_headers={"Cache-Control": "no-store"},
            )
        elif path == "/api/state":
            self._send_json(self.app.state())
        elif path == "/api/asset-image":
            self._handle_asset_image(parse_qs(parsed.query))
        elif path == "/api/asset-thumb":
            self._handle_asset_thumb(parse_qs(parsed.query))
        elif path == "/api/asset-video":
            self._handle_asset_video(parse_qs(parsed.query))
        elif path == "/api/asset-poster":
            self._handle_asset_poster(parse_qs(parsed.query))
        elif path == "/api/asset":
            asset_id = (parse_qs(parsed.query).get("asset_id") or [""])[0]
            try:
                self._send_json(self.app.asset_detail(asset_id=asset_id))
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=404)
        elif path == "/api/recall-rules":
            platform = (parse_qs(parsed.query).get("platform") or [""])[0]
            try:
                self._send_json(self.app.platform_rules(platform))
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=404)
        else:
            self._send_json({"ok": False, "error": "not found"}, status=404)

    def _handle_post(self) -> None:
        if self.try_handle_pipeline_api("POST"):
            return
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_POST_BYTES:
            self._reject(
                f"请求体过大（{length} 字节，上限 {MAX_POST_BYTES}）", status=413
            )
            return
        body = self.rfile.read(length) if length else b""
        try:
            if path == "/api/assets":
                self._handle_upload(body)
            elif path == "/api/describe":
                self._handle_describe(body)
            elif path == "/api/usage":
                payload = json.loads(body or b"{}")
                self._send_json(
                    self.app.mark_used(
                        asset_id=str(payload.get("asset_id", "")),
                        content_id=payload.get("content_id"),
                    )
                )
            elif path == "/api/asset-update":
                payload = json.loads(body or b"{}")
                raw_keywords = payload.get("keywords")
                if isinstance(raw_keywords, str):
                    raw_keywords = [
                        item.strip()
                        for item in re.split(r"[,，]", raw_keywords)
                        if item.strip()
                    ]
                self._send_json(
                    self.app.update_asset(
                        asset_id=str(payload.get("asset_id", "")),
                        summary=payload.get("summary"),
                        details=payload.get("details"),
                        keywords=raw_keywords,
                        process=payload.get("process"),
                        sub_process=payload.get("sub_process"),
                    )
                )
            elif path == "/api/asset-delete":
                payload = json.loads(body or b"{}")
                self._send_json(
                    self.app.delete_asset(asset_id=str(payload.get("asset_id", "")))
                )
            elif path == "/api/recall-rules":
                payload = json.loads(body or b"{}")
                self._send_json(
                    self.app.save_platform_rules(
                        str(payload.get("platform", "")), payload.get("rules") or payload
                    )
                )
            elif path == "/api/recall-rules-reset":
                payload = json.loads(body or b"{}")
                self._send_json(self.app.reset_platform_rules(str(payload.get("platform", ""))))
            elif path == "/api/recall":
                payload = json.loads(body or b"{}")
                top_k = payload.get("top_k")
                self._send_json(
                    self.app.recall(
                        query=str(payload.get("query", "")),
                        top_k=int(top_k) if top_k else None,
                        platform=str(payload.get("platform", "")),
                    )
                )
            elif path == "/api/caption":
                payload = json.loads(body or b"{}")
                raw_ids = payload.get("asset_ids") or []
                self._send_json(
                    self.app.caption(
                        platform=str(payload.get("platform", "")),
                        asset_ids=[str(item) for item in raw_ids],
                        extra_note=str(payload.get("extra_note", "")),
                        language=str(payload.get("language", "") or ""),
                        bilingual=bool(payload.get("bilingual")),
                        pair=tuple(str(item) for item in (payload.get("pair") or [])),
                    )
                )
            elif path == "/api/export":
                payload = json.loads(body or b"{}")
                raw_slots = payload.get("slots") or []
                raw_caption = payload.get("caption")
                self._send_json(
                    self.app.export(
                        platform=str(payload.get("platform", "")),
                        slots=[
                            item for item in raw_slots if isinstance(item, dict)
                        ],
                        caption=raw_caption if isinstance(raw_caption, dict) else None,
                    )
                )
            elif path == "/api/vision-check":
                self._send_json(self.app.vision_check())
            elif path == "/api/precheck":
                payload = json.loads(body or b"{}")
                size = payload.get("size")
                self._send_json(
                    self.app.precheck(
                        content_hash=str(payload.get("hash", "")),
                        size=int(size) if size else None,
                    )
                )
            else:
                self._send_json({"ok": False, "error": "not found"}, status=404)
        except LicenseDeclarationError as exc:
            # 授权依据没写清楚：不是"请求格式错"，是"这张图现在不能入库"，
            # 用单独的错误码让前端能提示"请补授权依据"而不是笼统的"请求不合法"
            self._send_json(
                {"ok": False, "error": str(exc), "license_required": True}, status=400
            )
        except (UnsupportedMediaError, DuplicateMediaError) as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=400)
        except VisionRequiredError as exc:
            self._send_json(
                {"ok": False, "error": str(exc), "vision_required": True}, status=403
            )
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json({"ok": False, "error": f"请求不合法：{exc}"}, status=400)

    def _handle_patch(self) -> None:
        """审批与排期改动用 PATCH（契约 §7）；本进程直接转给接口层。"""
        if self.try_handle_pipeline_api("PATCH"):
            return
        self._send_json({"ok": False, "error": "not found"}, status=404)

    def _handle_delete(self) -> None:
        """凭据吊销用 DELETE（契约 §7）。"""
        if self.try_handle_pipeline_api("DELETE"):
            return
        self._send_json({"ok": False, "error": "not found"}, status=404)

    def do_OPTIONS(self) -> None:  # noqa: N802 - 标准库命名
        """预检请求：只对同源页面发 CORS 许可头，跨站预检直接 403。

        以前这里无条件回 `Access-Control-Allow-Origin: *`，等于替任意网页
        打开了本机控制台的读接口（配合 Host 伪造还能绕过同源策略）。
        """
        if not self.host_allowed():
            self._send_json(
                {"ok": False, "error": "只接受本机地址访问（Host 头不是回环名或本机 IP）"},
                status=403,
            )
            return
        if not self.origin_allowed():
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(204)
        self.send_header("Allow", "GET, POST, PATCH, DELETE, OPTIONS")
        self.send_header("Vary", "Origin")
        origin = self.cors_origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Actor")
            self.send_header(
                "Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE, OPTIONS"
            )
            self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _pipeline_console(self) -> Any:
        """取内容流水线控制台。

        ⚠️ 必须是**服务级共享实例**：handler 是每请求新建的，如果在这里懒建，
        每个请求都会拿到一份全新的内存状态（提交的草稿下一个请求就没了）。
        实例由 `create_server` 在启动时建好并挂在服务上。
        """
        if self.pipeline is None:
            raise RuntimeError(
                "审批台未接线：请通过 create_server(..., pipeline=PipelineConsole(...)) 启动"
            )
        return self.pipeline

    def _parse_upload(self, body: bytes) -> tuple[dict[str, str], str, bytes]:
        """解析 multipart 上传，返回 (表单字段, 文件名, 文件内容)。"""
        content_type = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in content_type or "boundary=" not in content_type:
            raise ValueError("需要 multipart/form-data 上传")
        boundary = content_type.split("boundary=", 1)[1].strip().strip('"')
        fields, files = parse_multipart(body, boundary)
        if "file" not in files:
            raise ValueError("缺少 file 字段")
        file_name, data = files["file"]
        return fields, file_name, data

    def _handle_upload(self, body: bytes) -> None:
        """入库：表单里带描述就用表单的，空着则由应用层自动生成。"""
        fields, file_name, data = self._parse_upload(body)
        keywords = tuple(
            item.strip() for item in (fields.get("keywords") or "").split(",") if item.strip()
        )
        self._send_json(
            self.app.upload(
                file_name=file_name,
                data=data,
                process=fields.get("process", "").strip(),
                sub_process=fields.get("sub_process", "").strip(),
                keywords=keywords,
                summary=fields.get("summary", "").strip(),
                details=fields.get("details", "").strip(),
                vision_ticket=fields.get("vision_ticket", "").strip(),
                source_type=fields.get("source_type", "").strip() or SOURCE_TYPE_SELF_SHOT,
                authorization=fields.get("authorization", "").strip(),
                uploaded_by=fields.get("uploaded_by", "").strip(),
            )
        )

    def _handle_describe(self, body: bytes) -> None:
        """选图后自动生成描述（不入库）。"""
        fields, file_name, data = self._parse_upload(body)
        self._send_json(
            self.app.describe(
                file_name=file_name,
                data=data,
                # 页面传来的就是用户在下拉框里选的东西，**原样透传**：
                # 空的子类是有意义的（「人员」这类品类本来就没有子类），
                # 一旦改写成"未分类"，用户手选的品类就对不上库里的品类清单，
                # 会被判成"没能判断出品类"而丢掉。
                process=fields.get("process", "").strip(),
                sub_process=fields.get("sub_process", "").strip(),
            )
        )

    def _handle_asset_image(self, query: dict[str, list[str]]) -> None:
        """素材预览：按 asset_id 回传文件本体（图片直接看，视频可播放）。"""
        asset_id = (query.get("asset_id") or [""])[0]
        asset = self.app.asset_by_id(asset_id)
        if asset is None:
            self._send_json({"ok": False, "error": "素材不存在"}, status=404)
            return
        path = self.app.media_path(asset)
        if path is None:
            self._send_json({"ok": False, "error": "素材文件已不在磁盘上"}, status=404)
            return
        try:
            data, content_type = _preview_payload(path)
        except UnsupportedPsdError as exc:
            self._send_json({"ok": False, "error": f"PSD 无法预览：{exc}"}, status=500)
            return
        except OSError as exc:
            self._send_json({"ok": False, "error": f"读取失败：{exc}"}, status=500)
            return
        self._send_file(data, content_type)

    def _handle_asset_video(self, query: dict[str, list[str]]) -> None:
        """视频预览：HEVC 等浏览器放不了的编码先转成 H.264（带缓存），再按 Range 回传。"""
        asset_id = (query.get("asset_id") or [""])[0]
        asset = self.app.asset_by_id(asset_id)
        if asset is None:
            self._send_json({"ok": False, "error": "素材不存在"}, status=404)
            return
        path = self.app.media_path(asset)
        if path is None:
            self._send_json({"ok": False, "error": "素材文件已不在磁盘上"}, status=404)
            return
        playable = ensure_playable(
            path, cache_root=playback_cache_root_for(self.app.media_root)
        )
        if playable is None:
            self._send_json(
                {
                    "ok": False,
                    "error": "这个视频的编码浏览器放不了（常见是 HEVC），转码也没成功。",
                },
                status=415,
            )
            return
        try:
            data = playable.read_bytes()
        except OSError as exc:
            self._send_json({"ok": False, "error": f"读取失败：{exc}"}, status=500)
            return
        self._send_file(data, "video/mp4")

    def _handle_asset_poster(self, query: dict[str, list[str]]) -> None:
        """视频封面：取首帧当 JPEG（列表与召回候选都用它，避免播放器黑块）。"""
        asset_id = (query.get("asset_id") or [""])[0]
        asset = self.app.asset_by_id(asset_id)
        if asset is None:
            self._send_json({"ok": False, "error": "素材不存在"}, status=404)
            return
        path = self.app.media_path(asset)
        if path is None:
            self._send_json({"ok": False, "error": "素材文件已不在磁盘上"}, status=404)
            return
        data = poster_frame(
            path, cache_root=playback_cache_root_for(self.app.media_root)
        )
        if data is None:
            self._send_json(
                {"ok": False, "error": "抽不出视频首帧。"}, status=500
            )
            return
        self._send_bytes(
            data, "image/jpeg", extra_headers={"Cache-Control": "private, max-age=86400"}
        )

    def _handle_asset_thumb(self, query: dict[str, list[str]]) -> None:
        """缩略图：卡片用 480px、放大预览用 1600px，比原图小两个数量级。"""
        asset_id = (query.get("asset_id") or [""])[0]
        asset = self.app.asset_by_id(asset_id)
        if asset is None:
            self._send_json({"ok": False, "error": "素材不存在"}, status=404)
            return
        path = self.app.media_path(asset)
        if path is None:
            self._send_json({"ok": False, "error": "素材文件已不在磁盘上"}, status=404)
            return
        try:
            width = int((query.get("w") or [""])[0])
        except ValueError:
            width = THUMB_DEFAULT_WIDTH
        data = render_thumb(
            path, width, cache_root=thumb_cache_root_for(self.app.media_root)
        )
        if data is None:  # PSD / 视频 / 没装 ffmpeg：退回原图（行为与以前一致）
            self._handle_asset_image(query)
            return
        self._send_bytes(
            data,
            "image/jpeg",
            extra_headers={"Cache-Control": "private, max-age=86400"},
        )

    def _send_file(self, data: bytes, content_type: str) -> None:
        """发送文件内容；支持 Range，否则视频无法拖动进度。"""
        total = len(data)
        start, end, partial = 0, total - 1, False
        match = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or "")
        if match and (match.group(1) or match.group(2)):
            if match.group(1):
                start = int(match.group(1))
                end = int(match.group(2)) if match.group(2) else total - 1
            else:
                start = max(0, total - int(match.group(2)))
            end = min(end, total - 1)
            if start > end or start >= total:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{total}")
                self.end_headers()
                return
            partial = True
        chunk = data[start : end + 1]
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(chunk)))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "private, max-age=600")
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        self.end_headers()
        try:
            self.wfile.write(chunk)
        except OSError as exc:  # 图片还没传完浏览器就关页了
            if not _is_client_disconnect(exc):
                raise

    def _send_json(self, payload: dict[str, Any], *, status: int = 200) -> None:
        self._send_bytes(
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8",
            status=status,
        )

    def _send_bytes(
        self,
        data: bytes,
        content_type: str,
        *,
        status: int = 200,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            # 只回显同源 Origin：以前无条件下发 ACAO: *，任意网页都能读这个接口。
            # getattr 兜底：单测里用裸 Stub 直接调 _send_bytes，没有 mixin 的这个方法。
            cors = getattr(self, "cors_origin", None)
            origin = cors() if callable(cors) else None
            if origin:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
            for name, value in (extra_headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)
        except OSError as exc:  # 客户端已断开（关页、切标签、取消请求）
            if not _is_client_disconnect(exc):
                raise


def _is_client_disconnect(exc: BaseException) -> bool:
    """浏览器关页、切标签或取消请求时会中断连接，这是正常的，不该在控制台刷报错。"""
    return isinstance(
        exc,
        (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, TimeoutError),
    )


def _default_pipeline_console() -> Any:
    """默认审批台：**演示接线**（内存存储 + 假队列 + 占位账号）。

    真实接线由部署层调用 `pulse.api.wiring.build_service_app()` 注入
    `PipelineConsole(app=...)`；这里保证"双击启动就有审批台可用"，
    并在页面上把"演示"标注出来，不让人误以为已经连上真实账号。
    """
    from pulse.api.wiring import build_demo_app
    from pulse.console.pipeline import PipelineConsole

    print(
        "提示：审批台正在使用演示接线（内存存储 + 假队列 + 占位账号，不会真的发到平台）。"
        "真实账号请在部署层用 build_service_app() 注入。",
        flush=True,
    )
    return PipelineConsole(app=build_demo_app(), demo=True)


def create_server(
    app: MediaConsoleApp,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    pipeline: Any = None,
) -> ThreadingHTTPServer:
    """创建控制台 HTTP 服务（port=0 时由系统分配空闲端口）。

    `pipeline` 是内容流水线控制台（审批台）。传 None 时**在启动时**建一个演示接线，
    并把契约 §7 的 11 个端点挂到 `/api/v1/*`，页面因此用的是真实 HTTP 调用。

    注意是"启动时建一次"而不是"每请求懒建"：handler 是每请求新建的，
    懒建会让每个请求拿到一份全新的内存状态（提交的草稿下一个请求就没了）。
    """
    # 只允许绑本机：误绑 0.0.0.0 会把素材库和磁盘路径暴露给整个局域网
    ensure_local_bind(host)
    console = pipeline if pipeline is not None else _default_pipeline_console()
    attrs: dict[str, Any] = {
        "app": app,
        "pipeline": console,
        "pipeline_app": console.app,
    }
    handler = type("BoundHandler", (_Handler,), attrs)
    return ThreadingHTTPServer((host, port), handler)


def main() -> None:  # pragma: no cover - 手工启动入口
    import argparse

    parser = argparse.ArgumentParser(description="Pulse 素材库控制台")
    parser.add_argument("--rag-root", default="RAG知识库/图片描述")
    parser.add_argument("--media-root", default="../菲美得产品图片")
    parser.add_argument("--ledger", default=".pulse/media_ledger.sqlite3")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    app = MediaConsoleApp(
        rag_root=args.rag_root,
        media_root=args.media_root,
        ledger_path=args.ledger,
        config=RecallConfig(brand=BRAND_NAME),
    )
    server = create_server(app, host=args.host, port=args.port)
    print(f"素材库控制台已启动：http://{args.host}:{server.server_address[1]}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:  # pragma: no cover
        server.shutdown()


if __name__ == "__main__":  # pragma: no cover
    main()
