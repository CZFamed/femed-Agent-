"""素材复核标记与发布前审核台账（所有者：root）。

记两件不同的事：

1. **复核标记（第 3 步）**：视觉识别多看三个"要不要人再看一眼"的布尔——
   `has_third_party_mark`（他人商标/铭牌/水印）、`has_customer_doc`（客户文件涉密）、
   `has_safety_issue`（防护缺失）。**入库时只提示、不阻断**：2026-09 那次写死名单
   把整条上传挡死的教训还写在 CHANGELOG 里，识别本身也会错，拿它当入库门禁等于让
   模型决定素材能不能进库。
2. **发布前审核（第 4 步）**：真正发出去之前，把 `license_status` 和 `review_flags`
   一起过一遍。硬拦截两条：客户文件（涉密，无豁免——发了可能直接违约客户保密约定）、
   防护缺失（护罩打开/没戴护目镜/吊装下方站人，管理员可写明理由豁免并留痕）。
   他人商标只是软提示，可放行。

**没有人脸标记**：肖像权由拍摄人员当场保证（2026-11-26 决策），识别结果不参与判定，
老素材描述头里残留的 `face` 读入时会被忽略。

纪律（与 `compliance/sanctions.py` 同）：这里给的是"要谁看一眼、看什么"，
不输出"这张图合法 / 无风险"的结论。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

#: 画面中有他人商标 / 铭牌 / 水印 → 软提示：确认商标使用权
REVIEW_THIRD_PARTY_MARK = "third_party_mark"
#: 画面中有客户文件（图纸 / 程序屏 / 订单标签）→ 涉密，不得发布
REVIEW_CUSTOMER_DOC = "customer_doc"
#: 画面中有防护缺失（护罩打开 / 未戴 PPE / 吊装下方站人）→ 拦截，可豁免
REVIEW_SAFETY = "safety_issue"

#: 标记顺序即展示顺序（拦截项在前）
REVIEW_KEYS: tuple[str, ...] = (
    REVIEW_CUSTOMER_DOC,
    REVIEW_SAFETY,
    REVIEW_THIRD_PARTY_MARK,
)

#: 会拦住发布的标记；其余只做软提示
BLOCKING_KEYS: frozenset[str] = frozenset({REVIEW_CUSTOMER_DOC, REVIEW_SAFETY})

#: 可以管理员豁免的拦截项（客户文件不在此列：涉密没有"通融"这一说）
WAIVABLE_KEYS: frozenset[str] = frozenset({REVIEW_SAFETY})

#: 人话标签（控制台徽标、台账、错误消息都用这套）
REVIEW_LABELS: dict[str, str] = {
    REVIEW_CUSTOMER_DOC: "画面中有客户文件",
    REVIEW_SAFETY: "画面中有防护缺失",
    REVIEW_THIRD_PARTY_MARK: "画面中有他人商标/铭牌",
}

#: 给上传者的一句操作提示（"要做什么"，不是"能不能用"）
REVIEW_HINTS: dict[str, str] = {
    REVIEW_CUSTOMER_DOC: "涉密：客户图号、图纸、订单信息不得外流，默认不发布。",
    REVIEW_SAFETY: "护罩、护目镜、耳塞、吊装下方站人这些，欧洲买家审核会直接问；"
    "发之前补拍或裁掉。",
    REVIEW_THIRD_PARTY_MARK: "发之前确认：这块牌子/水印不是别人的商标，或我们有权使用。",
}

#: 模型 JSON 字段 → 标记键
MODEL_FLAG_FIELDS: dict[str, str] = {
    "has_third_party_mark": REVIEW_THIRD_PARTY_MARK,
    "has_customer_doc": REVIEW_CUSTOMER_DOC,
    "has_safety_issue": REVIEW_SAFETY,
}

#: 复核来源（描述头里的 review_source）
REVIEW_SOURCE_VISION = "vision"
REVIEW_SOURCE_MANUAL = "manual"
REVIEW_SOURCE_NONE = "none"

#: 只有这两个许可状态能发布（契约 INTERFACES.md:53）
PUBLISHABLE_LICENSES = frozenset({"owned", "licensed"})

_TRUTHY = frozenset({"1", "true", "yes", "y", "t", "是", "有"})


def parse_flag(value: Any) -> bool:
    """把模型/表单里的"是/否"解析成布尔；认不出来当 False（失败关闭的是发布，不是入库）。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    return text in _TRUTHY


def normalize_keys(values: Iterable[Any] | None) -> tuple[str, ...]:
    """把各种写法（模型字段名 / 标记键 / 描述头列表）归一成有序标记元组。"""
    if not values:
        return ()
    if isinstance(values, Mapping):
        items: Iterable[Any] = [key for key, on in values.items() if parse_flag(on)]
    elif isinstance(values, str):
        items = [values]
    else:
        # 序列表示"这些标记命中"（描述头里的列表 / 变体字段），按名字收下即可
        items = [key for key in values if isinstance(key, str)]
    found: set[str] = set()
    for raw in items:
        key = str(raw).strip().lower()
        key = MODEL_FLAG_FIELDS.get(key, key)
        if key in REVIEW_KEYS:
            found.add(key)
    return tuple(key for key in REVIEW_KEYS if key in found)


def classify(review_flags: Iterable[Any] | None) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """拆成（硬拦截, 软提示）两组标记键。"""
    keys = normalize_keys(review_flags)
    blocking = tuple(key for key in keys if key in BLOCKING_KEYS)
    warnings = tuple(key for key in keys if key not in BLOCKING_KEYS)
    return blocking, warnings


@dataclass(frozen=True)
class ReviewFlags:
    """三个复核标记的值对象（素材描述头 / 登记表 / 变体字段里都存成"命中的键列表"）。"""

    third_party_mark: bool = False
    customer_doc: bool = False
    safety_issue: bool = False

    # ---- 构造 -------------------------------------------------------
    @classmethod
    def from_keys(cls, keys: Iterable[Any] | None) -> "ReviewFlags":
        active = set(normalize_keys(keys))
        return cls(
            third_party_mark=REVIEW_THIRD_PARTY_MARK in active,
            customer_doc=REVIEW_CUSTOMER_DOC in active,
            safety_issue=REVIEW_SAFETY in active,
        )

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, Any] | None) -> "ReviewFlags":
        """接受模型字段名（has_customer_doc…）或标记键（customer_doc…）两种写法。"""
        if not mapping:
            return cls()
        active = set(normalize_keys(mapping))
        return cls.from_keys(active)

    @classmethod
    def from_header(cls, header: Mapping[str, Any] | None) -> "ReviewFlags":
        """从描述文件的 YAML 头读（`review_flags: ["customer_doc"]`）。"""
        if not header:
            return cls()
        return cls.from_keys(header.get("review_flags"))

    # ---- 读出 -------------------------------------------------------
    @property
    def keys(self) -> tuple[str, ...]:
        pairs = (
            (REVIEW_THIRD_PARTY_MARK, self.third_party_mark),
            (REVIEW_CUSTOMER_DOC, self.customer_doc),
            (REVIEW_SAFETY, self.safety_issue),
        )
        return tuple(key for key, on in pairs if on)

    @property
    def is_empty(self) -> bool:
        return not self.keys

    @property
    def blocking_keys(self) -> tuple[str, ...]:
        return classify(self.keys)[0]

    @property
    def warning_keys(self) -> tuple[str, ...]:
        return classify(self.keys)[1]

    @property
    def labels(self) -> tuple[str, ...]:
        return tuple(REVIEW_LABELS.get(key, key) for key in self.keys)

    def to_header(self) -> list[str]:
        """写进描述头的形态：只列命中的键（空则空列表，别写三个 false 占行）。"""
        return list(self.keys)

    def to_mapping(self) -> dict[str, bool]:
        """给模型字段名口径的调用方（如变体 fields）。"""
        return {
            "has_third_party_mark": self.third_party_mark,
            "has_customer_doc": self.customer_doc,
            "has_safety_issue": self.safety_issue,
        }

    def to_payload(self) -> dict[str, Any]:
        return {"keys": list(self.keys), "labels": list(self.labels)}


# ---------------------------------------------------------------- 发布前审核

BLOCK = "block"
WARN = "warn"
PASS = "pass"
#: 管理员豁免后放行（台账里要能看出"拦过、有人签字放行的"）
OVERRIDE = "override"


@dataclass(frozen=True)
class ReviewFinding:
    """发布前审核的一条结论（rule 命名与 compliance 域保持一致）。"""

    rule: str
    level: str  # block | warn
    file_name: str
    message: str
    key: str = ""
    #: 管理员可在写明理由后放行（防护缺失属于现场判断；涉密文件不可豁免）
    waivable: bool = False

    def as_payload(self) -> dict[str, Any]:
        return {
            "rule": self.rule,
            "level": self.level,
            "file_name": self.file_name,
            "message": self.message,
            "key": self.key,
            "waivable": self.waivable,
        }


@dataclass(frozen=True)
class MediaReviewEntry:
    """一次发布里的一张素材：它叫什么、许可什么状态、认出过什么。"""

    file_name: str
    #: 默认是**空**而不是 "owned"：没登记许可就是没登记，必须由评估环节拦下来。
    #: 以前默认 "owned" 等于"没填就当作自有素材"，一张来源不明的图能直接过闸。
    license_status: str = ""
    asset_id: str = ""
    review_flags: tuple[str, ...] = ()
    review_source: str = ""

    @classmethod
    def from_asset(cls, asset: Any) -> "MediaReviewEntry":
        """从 `MediaAsset`（或任何带同名属性的对象）构造；刻意不 import catalog，避免循环依赖。"""
        return cls(
            file_name=str(getattr(asset, "file_name", "") or ""),
            license_status=str(getattr(asset, "license_status", "") or ""),
            asset_id=str(getattr(asset, "asset_id", "") or ""),
            review_flags=normalize_keys(getattr(asset, "review_flags", ())),
            review_source=str(getattr(asset, "review_source", "") or ""),
        )


@dataclass(frozen=True)
class GateDecision:
    """发布前审核结论：能不能发、为什么、谁签的字（台账要落这些）。"""

    allowed: bool
    findings: tuple[ReviewFinding, ...] = ()
    entries: tuple[MediaReviewEntry, ...] = field(default_factory=tuple)
    checked_at: str = ""
    #: 管理员豁免过的拦截（台账里 decision 记为 override，note 写明原判定）
    overridden: bool = False

    @property
    def blocking(self) -> tuple[ReviewFinding, ...]:
        return tuple(finding for finding in self.findings if finding.level == BLOCK)

    @property
    def warnings(self) -> tuple[ReviewFinding, ...]:
        return tuple(finding for finding in self.findings if finding.level == WARN)

    @property
    def notices(self) -> tuple[ReviewFinding, ...]:
        """软提示：显示给人看，但不拦审批、也不强制逐条复核。"""
        return self.warnings

    @property
    def must_review(self) -> bool:
        """只有真拦截才需要"必须逐条复核"；软提示不算（否则等于变相拦截）。"""
        return bool(self.blocking)

    @property
    def overridable(self) -> bool:
        """有拦截、且每一条都允许管理员豁免。"""
        return bool(self.blocking) and all(item.waivable for item in self.blocking)

    @property
    def decision(self) -> str:
        if self.blocking and not self.allowed:
            return BLOCK
        if self.overridden:
            return OVERRIDE
        return WARN if self.warnings else PASS

    def summary(self) -> str:
        if self.blocking and not self.allowed:
            return f"发布前审核不通过：{self.blocking[0].message}"
        if self.blocking:
            return f"发布前审核已由管理员豁免 {len(self.blocking)} 条拦截：{self.blocking[0].message}"
        if self.warnings:
            return f"发布前审核有 {len(self.warnings)} 条提示（可放行，建议确认）"
        return "发布前审核通过"

    def as_payload(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "decision": self.decision,
            "overridden": self.overridden,
            "overridable": self.overridable,
            "must_review": self.must_review,
            "summary": self.summary(),
            "findings": [finding.as_payload() for finding in self.findings],
            "checked_at": self.checked_at,
        }


def assess_publish(entries: Sequence[MediaReviewEntry], *, checked_at: str = "") -> GateDecision:
    """发布前把每张素材的许可状态与复核标记过一遍。

    - 许可不是 owned/licensed（含空）→ 拦截（契约只允许这两个值发布）
    - 认出了客户文件 → 拦截（涉密，不可豁免）
    - 认出了防护缺失 → 拦截，管理员可写明理由豁免
    - 他人商标 → 软提示，可放行
    """
    findings: list[ReviewFinding] = []
    for entry in entries:
        license_status = (entry.license_status or "").strip().lower()
        if license_status not in PUBLISHABLE_LICENSES:
            findings.append(
                ReviewFinding(
                    rule="copyright.license_pending",
                    level=BLOCK,
                    file_name=entry.file_name,
                    key="license_status",
                    message=(
                        f"素材 {entry.file_name} 的许可状态是「{license_status or '未登记'}」，"
                        "不能发布：外部素材须先完成授权登记（需求 FR-5）"
                    ),
                )
            )
            continue
        flags = ReviewFlags.from_keys(entry.review_flags)
        for key in flags.keys:
            if key == REVIEW_CUSTOMER_DOC:
                findings.append(
                    ReviewFinding(
                        rule="copyright.customer_document",
                        level=BLOCK,
                        file_name=entry.file_name,
                        key=key,
                        message=(
                            f"素材 {entry.file_name} 画面里有客户文件（图纸/程序屏/订单标签），"
                            "涉密，不得发布；如确需使用请裁掉或重新拍摄"
                        ),
                    )
                )
            elif key == REVIEW_SAFETY:
                findings.append(
                    ReviewFinding(
                        rule="safety.missing_protection",
                        level=BLOCK,
                        file_name=entry.file_name,
                        key=key,
                        waivable=True,
                        message=(
                            f"素材 {entry.file_name} 画面里有防护缺失（护罩打开/未戴护目镜或耳塞/"
                            "吊装物下方站人/无劳保鞋）：欧洲买家审核会直接看这一项，建议补拍或裁剪；"
                            "确需发布由管理员写明理由放行"
                        ),
                    )
                )
            else:
                findings.append(
                    ReviewFinding(
                        rule="copyright.third_party_mark",
                        level=WARN,
                        file_name=entry.file_name,
                        key=key,
                        message=(
                            f"素材 {entry.file_name} 画面中有他人商标/铭牌/水印："
                            "建议发布前确认不是别家商标；只是提示，不拦发布"
                        ),
                    )
                )
    return GateDecision(
        allowed=not any(finding.level == BLOCK for finding in findings),
        findings=tuple(findings),
        entries=tuple(entries),
        checked_at=checked_at or datetime.now(timezone.utc).isoformat(),
    )


# ---------------------------------------------------------------- 审核台账
_AUDIT_SCHEMA = """
CREATE TABLE IF NOT EXISTS publish_review (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    variant_id     TEXT NOT NULL DEFAULT '',
    asset_id       TEXT NOT NULL DEFAULT '',
    file_name      TEXT NOT NULL DEFAULT '',
    license_status TEXT NOT NULL DEFAULT '',
    review_flags   TEXT NOT NULL DEFAULT '[]',
    decision       TEXT NOT NULL,             -- pass | warn | block | override
    actor          TEXT NOT NULL DEFAULT '',
    note           TEXT NOT NULL DEFAULT '',
    decided_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_publish_review_variant ON publish_review (variant_id, decided_at);
CREATE INDEX IF NOT EXISTS idx_publish_review_asset ON publish_review (asset_id, decided_at);
"""


class PublishAuditLedger:
    """发布审核台账（sqlite3，每次操作独立连接，多线程安全）。

    记的是"谁、什么时候、看了哪张图、据什么状态判了 pass/warn/block"。
    被拦下的发布也要落一行——没发出去的决定同样需要能解释。
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_AUDIT_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def record(
        self,
        entry: MediaReviewEntry,
        *,
        decision: str,
        variant_id: str = "",
        actor: str = "",
        note: str = "",
        decided_at: datetime | str | None = None,
    ) -> int:
        stamp = (
            decided_at.isoformat()
            if isinstance(decided_at, datetime)
            else (decided_at or datetime.now(timezone.utc).isoformat())
        )
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO publish_review"
                " (variant_id, asset_id, file_name, license_status, review_flags,"
                "  decision, actor, note, decided_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    variant_id,
                    entry.asset_id,
                    entry.file_name,
                    entry.license_status,
                    json.dumps(list(entry.review_flags), ensure_ascii=False),
                    decision,
                    actor,
                    note,
                    stamp,
                ),
            )
        return int(cursor.lastrowid or 0)

    def record_decision(
        self,
        decision: GateDecision,
        *,
        variant_id: str = "",
        actor: str = "",
        note: str = "",
        decided_at: datetime | str | None = None,
    ) -> int:
        """把一次审核结论整体落账（每张素材一行），返回写入行数。"""
        rows = 0
        for entry in decision.entries:
            self.record(
                entry,
                decision=decision.decision,
                variant_id=variant_id,
                actor=actor,
                note=note,
                decided_at=decided_at,
            )
            rows += 1
        return rows

    def history(
        self,
        *,
        variant_id: str | None = None,
        asset_id: str | None = None,
        decision: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if variant_id:
            clauses.append("variant_id = ?")
            params.append(variant_id)
        if asset_id:
            clauses.append("asset_id = ?")
            params.append(asset_id)
        if decision:
            clauses.append("decision = ?")
            params.append(decision)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT variant_id, asset_id, file_name, license_status, review_flags,"
                f" decision, actor, note, decided_at FROM publish_review{where}"
                " ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            try:
                item["review_flags"] = json.loads(item.get("review_flags") or "[]")
            except (TypeError, ValueError):
                item["review_flags"] = []
            result.append(item)
        return result

    def count(self, *, decision: str | None = None) -> int:
        with self._connect() as conn:
            if decision:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM publish_review WHERE decision = ?", (decision,)
                ).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) AS n FROM publish_review").fetchone()
        return int(row["n"]) if row else 0


def entries_from_records(records: Iterable[Any]) -> tuple[MediaReviewEntry, ...]:
    """把 ``media_assets`` 记录（契约 §6，``meta`` 里带 file_name / review_flags）转成审核条目。

    接受对象或字典：内容域不 import 素材域，素材域也不 import 内容域，只按属性/键读。
    """
    entries: list[MediaReviewEntry] = []
    for record in records:
        if isinstance(record, Mapping):
            meta = record.get("meta") or {}
            license_status = record.get("license_status") or ""
            oss_key = record.get("oss_key") or ""
            record_id = record.get("id") or ""
        else:
            meta = getattr(record, "meta", None) or {}
            license_status = getattr(record, "license_status", "") or ""
            oss_key = getattr(record, "oss_key", "") or ""
            record_id = getattr(record, "id", "") or ""
        if not isinstance(meta, Mapping):
            meta = {}
        file_name = str(meta.get("file_name") or "").strip()
        oss_text = str(oss_key)
        if not file_name:
            file_name = oss_text.rsplit("/", 1)[-1] if "/" in oss_text else oss_text
        entries.append(
            MediaReviewEntry(
                file_name=file_name,
                license_status=str(license_status),
                asset_id=str(meta.get("asset_id") or record_id),
                review_flags=normalize_keys(meta.get("review_flags")),
                review_source=str(meta.get("review_source") or ""),
            )
        )
    return tuple(entries)


class PublishReviewGate:
    """发布前的素材审核闸门（第 4 步）：判定 + 落台账。

    ``check`` 既给拦截结论也给"要人看哪几条"，并把这次判定写进审核台账——
    包括被拦下的发布（没发出去的决定同样要能解释）。
    """

    def __init__(self, ledger: PublishAuditLedger | None = None) -> None:
        self.ledger = ledger

    def check(
        self,
        variant_id: str,
        records: Iterable[Any],
        *,
        actor: str = "",
        note: str = "",
        persist: bool = True,
        now: datetime | str | None = None,
        allow_override: bool = False,
        override_note: str = "",
    ) -> GateDecision:
        """判定 + 落账。

        ``allow_override``：调用方已确认操作人有豁免权限（管理员），且拦截项可豁免时，
        判定改为放行、台账记 ``override`` 并写明原判定与理由——豁免本身必须留痕。
        """
        entries = entries_from_records(records)
        stamp = (
            now.isoformat()
            if isinstance(now, datetime)
            else (now or datetime.now(timezone.utc).isoformat())
        )
        decision = assess_publish(entries, checked_at=stamp)
        if allow_override and not decision.allowed and decision.overridable:
            reason = str(override_note or "").strip()
            blocked = "；".join(item.message for item in decision.blocking)
            decision = replace(decision, allowed=True, overridden=True)
            note = f"管理员豁免：{reason or '未写明理由'}｜原判定：{blocked}"
        if persist and self.ledger is not None:
            self.ledger.record_decision(
                decision, variant_id=variant_id, actor=actor, note=note, decided_at=stamp
            )
        return decision

    def peek(
        self, variant_id: str, records: Iterable[Any], *, now: datetime | str | None = None
    ) -> GateDecision:
        """只看不记账（审批台列表刷新用，避免每次翻页都写一行台账）。"""
        return self.check(variant_id, records, persist=False, now=now)

