"""按平台的召回规则覆盖（所有者：root）。

默认口径写在 ``platforms.py`` 里（来自《四平台推荐风格与方式报告》）。但报告只是
"建议"，实际运营总会遇到：某个位次一直没素材想换个检索词、某段时间不想用人员
类图片、平台改版后每帖要多放两张……规则如果只能改代码，就得每次发版。

这里把"可改的那部分"落到素材库旁边的一份 JSON：

``<素材库>/Pulse召回规则.json``（与 ``Pulse导出`` / ``Pulse回收站`` 同级，老板能找到）

文件里只存**覆盖项**：没写的字段一律回落到 ``platforms.py`` 的默认值，所以
"恢复默认" = 删掉对应平台的键，不会把当年的默认值冻结在文件里。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable

from pulse.services.media.platforms import PlatformProfile, ShotSlot

#: 规则文件名（放在素材库同级目录）
RULES_FILE_NAME = "Pulse召回规则.json"

#: 允许的档位形态：空=不限
MEDIA_KINDS: tuple[str, ...] = ("", "image", "video")

MAX_TOP_K = 10
MAX_COOLDOWN_DAYS = 90
MIN_FRESHNESS_BOOST = 0.5
MAX_FRESHNESS_BOOST = 5.0

#: 位次数量：允许在默认格数基础上增删（报告建议 4~5 格，这里给到 12 格足够用）
MIN_SLOTS = 1
MAX_SLOTS = 12


def rules_path_for(media_root: str | Path) -> Path:
    """规则文件的默认位置：素材库的上一级目录。"""
    return Path(media_root).resolve().parent / RULES_FILE_NAME


def _str_items(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        parts: Iterable[Any] = value.replace("，", ",").split(",")
    elif isinstance(value, (list, tuple, set)):
        parts = value
    else:
        parts = [value]
    return tuple(str(item).strip() for item in parts if str(item).strip())


def _clamp_int(value: Any, *, low: int, high: int) -> int | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return None
    return max(low, min(high, number))


def _clamp_float(value: Any, *, low: float, high: float) -> float | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return round(max(low, min(high, number)), 2)


def normalize_platform(payload: dict[str, Any]) -> dict[str, Any]:
    """把前端发来的平台规则整理成可落盘的覆盖项（非法值一律丢弃/夹紧）。"""
    data: dict[str, Any] = {}
    if "enabled" in payload:
        data["enabled"] = bool(payload.get("enabled"))
    status = str(payload.get("status") or "").strip()
    if status:
        data["status"] = status
    top_k = _clamp_int(payload.get("top_k"), low=1, high=MAX_TOP_K)
    if top_k is not None:
        data["top_k"] = top_k
    cooldown = _clamp_int(payload.get("cooldown_days"), low=0, high=MAX_COOLDOWN_DAYS)
    if cooldown is not None:
        data["cooldown_days"] = cooldown
    boost = _clamp_float(
        payload.get("freshness_boost"),
        low=MIN_FRESHNESS_BOOST,
        high=MAX_FRESHNESS_BOOST,
    )
    if boost is not None:
        data["freshness_boost"] = boost
    excludes = _str_items(payload.get("exclude_categories"))
    if excludes:
        data["exclude_categories"] = list(excludes)
    terms = _str_items(payload.get("extra_terms"))
    if terms:
        data["extra_terms"] = list(terms)

    slot_count = _clamp_int(payload.get("slot_count"), low=MIN_SLOTS, high=MAX_SLOTS)
    if slot_count is not None:
        data["slot_count"] = slot_count

    slots: dict[str, dict[str, Any]] = {}
    raw_slots = payload.get("slots")
    if isinstance(raw_slots, dict):
        items: list[tuple[Any, Any]] = list(raw_slots.items())
    elif isinstance(raw_slots, list):
        items = [(index + 1, item) for index, item in enumerate(raw_slots)]
    else:
        items = []
    for raw_order, raw_slot in items:
        try:
            order = int(raw_order)
        except (TypeError, ValueError):
            continue
        if order <= 0 or not isinstance(raw_slot, dict):
            continue
        slot: dict[str, Any] = {}
        role = str(raw_slot.get("role") or "").strip()
        if role:
            slot["role"] = role
        processes = _str_items(raw_slot.get("processes"))
        if processes:
            slot["processes"] = list(processes)
        keywords = _str_items(raw_slot.get("keywords"))
        if keywords:
            slot["keywords"] = list(keywords)
        kind = str(raw_slot.get("media_kind") or "").strip().lower()
        if kind in MEDIA_KINDS:
            slot["media_kind"] = kind
        note = str(raw_slot.get("note") or "").strip()
        if note:
            slot["note"] = note
        if slot:
            slots[str(order)] = slot
    if slots:
        data["slots"] = slots
    return data


@dataclass(frozen=True)
class SlotRules:
    """一个位次的生效规则（已与默认值合并）。"""

    order: int
    role: str
    processes: tuple[str, ...]
    keywords: tuple[str, ...]
    media_kind: str
    note: str

    def as_payload(self) -> dict[str, Any]:
        return {
            "order": self.order,
            "role": self.role,
            "processes": list(self.processes),
            "keywords": list(self.keywords),
            "media_kind": self.media_kind,
            "note": self.note,
        }


@dataclass(frozen=True)
class PlatformRules:
    """一个平台的生效规则（``None`` 表示沿用全局 config）。"""

    key: str
    enabled: bool = True
    status: str = ""
    top_k: int | None = None
    cooldown_days: int | None = None
    freshness_boost: float | None = None
    exclude_categories: tuple[str, ...] = ()
    extra_terms: tuple[str, ...] = ()
    slots: dict[int, SlotRules] = field(default_factory=dict)
    slot_count: int = 0

    def slot(self, order: int) -> SlotRules | None:
        return self.slots.get(order)

    def as_payload(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "enabled": self.enabled,
            "status": self.status,
            "top_k": self.top_k,
            "cooldown_days": self.cooldown_days,
            "freshness_boost": self.freshness_boost,
            "exclude_categories": list(self.exclude_categories),
            "extra_terms": list(self.extra_terms),
            "slots": {str(order): rules.as_payload() for order, rules in self.slots.items()},
            "slot_count": self.slot_count,
        }


def resolve_platform(profile: PlatformProfile, raw: dict[str, Any] | None) -> PlatformRules:
    """把"默认口径 + 覆盖项"合成这个平台当前生效的规则。"""
    override = raw or {}
    defaults = list(profile.slots)
    default_count = len(defaults)
    raw_slots = override.get("slots") if isinstance(override.get("slots"), dict) else {}
    count = override.get("slot_count")
    if not isinstance(count, int) or not (MIN_SLOTS <= count <= MAX_SLOTS):
        highest = max((int(order) for order in raw_slots if str(order).isdigit()), default=0)
        count = max(default_count, highest)
    count = max(MIN_SLOTS, min(MAX_SLOTS, int(count)))
    slots: dict[int, SlotRules] = {}
    for order in range(1, count + 1):
        base = (
            defaults[order - 1]
            if order <= default_count
            else ShotSlot(order=order, role="补充画面", processes=(), keywords=(), media_kind="", note="")
        )
        slot_override = raw_slots.get(str(order)) or {}
        slots[order] = SlotRules(
            order=order,
            role=str(slot_override.get("role") or base.role),
            processes=tuple(slot_override.get("processes") or base.processes),
            keywords=tuple(slot_override.get("keywords") or base.keywords),
            media_kind=str(
                slot_override.get("media_kind")
                if slot_override.get("media_kind") is not None
                else base.media_kind
            ),
            note=str(slot_override.get("note") if slot_override.get("note") is not None else base.note),
        )
    return PlatformRules(
        key=profile.key,
        enabled=bool(override.get("enabled", True)),
        status=str(override.get("status") or ""),
        top_k=override.get("top_k"),
        cooldown_days=override.get("cooldown_days"),
        freshness_boost=override.get("freshness_boost"),
        exclude_categories=tuple(override.get("exclude_categories") or ()),
        extra_terms=tuple(override.get("extra_terms") or ()),
        slots=slots,
        slot_count=count,
    )


def apply_profile(profile: PlatformProfile, rules: PlatformRules) -> PlatformProfile:
    """按生效规则生成一个替换过位次口径的平台配置（``PlatformProfile`` 是冻结的）。

    生效规则里的格数可以比默认多（增格）或少（减格），所以按 ``rules.slots``
    的顺序重新拼一遍，而不是只在默认位次上打补丁。
    """
    defaults = {slot.order: slot for slot in profile.slots}
    slots: list[ShotSlot] = []
    for order in sorted(rules.slots):
        override = rules.slots[order]
        base = defaults.get(order)
        slots.append(
            ShotSlot(
                order=order,
                role=override.role,
                processes=override.processes,
                keywords=override.keywords,
                media_kind=override.media_kind,
                note=override.note if base is not None else (override.note or ""),
            )
        )
    return replace(profile, slots=tuple(slots), shot_count=len(slots))


def _diff_from_defaults(
    normalized: dict[str, Any], profile: PlatformProfile, current: PlatformRules
) -> dict[str, Any]:
    """只保留与"报告默认值"不同的项，避免把默认值冻结进文件。"""
    data = dict(normalized)
    default_slots = {slot.order: slot for slot in profile.slots}
    default_count = len(profile.slots)
    if current.slot_count != default_count:
        data["slot_count"] = current.slot_count
    else:
        data.pop("slot_count", None)
    kept_slots: dict[str, dict[str, Any]] = {}
    for order, effective in current.slots.items():
        default = default_slots.get(order)
        if default is None:
            # 新增的格：整格都是覆盖项，直接存非空字段
            extra: dict[str, Any] = {"role": effective.role}
            if effective.processes:
                extra["processes"] = list(effective.processes)
            if effective.keywords:
                extra["keywords"] = list(effective.keywords)
            if effective.media_kind:
                extra["media_kind"] = effective.media_kind
            if effective.note:
                extra["note"] = effective.note
            kept_slots[str(order)] = extra
            continue
        diffs: dict[str, Any] = {}
        if effective.role != default.role:
            diffs["role"] = effective.role
        if tuple(effective.processes) != tuple(default.processes):
            diffs["processes"] = list(effective.processes)
        if tuple(effective.keywords) != tuple(default.keywords):
            diffs["keywords"] = list(effective.keywords)
        if effective.media_kind != default.media_kind:
            diffs["media_kind"] = effective.media_kind
        if effective.note != default.note:
            diffs["note"] = effective.note
        if diffs:
            kept_slots[str(order)] = diffs
    if kept_slots:
        data["slots"] = kept_slots
    else:
        data.pop("slots", None)
    return data


class RecallRuleStore:
    """``Pulse召回规则.json`` 的读写（原子写，读的时候容错）。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"version": 1, "platforms": {}}
        if not isinstance(raw, dict):
            return {"version": 1, "platforms": {}}
        platforms = raw.get("platforms")
        if not isinstance(platforms, dict):
            platforms = {}
        return {"version": 1, "platforms": platforms}

    def get(self, platform_key: str) -> dict[str, Any]:
        platforms = self.load()["platforms"]
        item = platforms.get((platform_key or "").strip().lower())
        return dict(item) if isinstance(item, dict) else {}

    def save_platform(self, platform_key: str, payload: dict[str, Any]) -> dict[str, Any]:
        """保存一个平台的覆盖项；与默认值相同的字段不会写进文件。"""
        key = (platform_key or "").strip().lower()
        from pulse.services.media.platforms import platform_profile

        profile = platform_profile(key)
        if profile is None:
            raise ValueError(f"未知平台：{platform_key}")
        normalized = normalize_platform(payload or {})
        rules = resolve_platform(profile, normalized)
        diff = _diff_from_defaults(normalized, profile, rules)
        # 顶层字段里与默认相同的也丢掉
        default_boost = None
        if diff.get("top_k") == 1:
            diff.pop("top_k")
        if diff.get("freshness_boost") == default_boost:
            diff.pop("freshness_boost", None)
        if diff.get("enabled") is True:
            diff.pop("enabled")
        if diff.get("exclude_categories") == []:
            diff.pop("exclude_categories", None)
        if diff.get("extra_terms") == []:
            diff.pop("extra_terms", None)
        data = self.load()
        platforms = data["platforms"]
        before = json.dumps(platforms, ensure_ascii=False, sort_keys=True)
        if diff:
            platforms[key] = diff
        else:
            platforms.pop(key, None)
        after = json.dumps(platforms, ensure_ascii=False, sort_keys=True)
        if before != after:
            self._write(data)
        return platforms.get(key, {})

    def reset_platform(self, platform_key: str) -> bool:
        key = (platform_key or "").strip().lower()
        data = self.load()
        platforms = data["platforms"]
        if key not in platforms:
            return False
        platforms.pop(key)
        self._write(data)
        return True

    def _write(self, data: dict[str, Any]) -> None:
        """原子写；一个平台都没有时不留空文件（目录里少一个碍眼的文件）。"""
        platforms = data.get("platforms") or {}
        if not platforms:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)
