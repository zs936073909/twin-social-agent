"""共享领域模型、枚举常量与轻量数据校验工具。"""
from __future__ import annotations

import copy
import datetime as dt
import math
import re
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from twin.privacy import _to_bool

# 联系人关系类型枚举（与 PROJECT.md § 1.2 对齐）
RELATION_TYPES: tuple[str, ...] = ("dating", "friend", "work", "family")
RELATION_TYPE_LABELS: dict[str, str] = {
    "dating": "恋爱推进",
    "friend": "普通朋友",
    "work": "工作/客户",
    "family": "家人长辈",
}

# 与现网 store.py / advisor.py / engine.py 完全一致的枚举集合
ZONES: tuple[str, ...] = ("mutual", "insufficient_evidence", "imbalanced", "rejected")
TIERS: tuple[str, ...] = ("push", "keep", "down", "paused")
PURSUIT_STAGES: tuple[str, ...] = (
    "icebreak",
    "attraction",
    "comfort",
    "ready_to_meet",
    "warm_hold",
    "archived",
)
ESCALATE_KINDS: tuple[str, ...] = (
    "invite_meet_relation",
    "rejected_cold",
    "missing_fact",
    "api_failure",
    "cross_contact_leak",
    "work_commitment",
    "family_urgent",
    "friend_boundary",
    "send_failed",
)
OPEN_LOOP_STATUSES: tuple[str, ...] = ("open", "done", "expired", "dismissed")

# 严格匹配精确 10 字符 YYYY-MM-DD（禁止尾部换行与非 ASCII 数字）
_ISO_DATE_RE = re.compile(r"\A\d{4}-\d{2}-\d{2}\Z", re.ASCII)


def _safe_float(value: Any, default: float = 0.0) -> float:
    """安全转为有限浮点数；bool/None/脏字符串/NaN/Inf 均回退至 default。"""
    if isinstance(value, bool) or value is None:
        return default
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return num if math.isfinite(num) else default


def _safe_int(value: Any, default: int = 0) -> int:
    """安全转为整数；bool/None/浮点字符串/NaN/Inf 均回退至 default；保留 >2^53 整数精度。"""
    if isinstance(value, bool) or value is None:
        return default
    try:
        if isinstance(value, str):
            s = value.strip()
            if not s:
                return default
            return int(s)
        if isinstance(value, int):
            return value
        num = float(value)
        if not math.isfinite(num):
            return default
        return int(num)
    except (TypeError, ValueError, OverflowError):
        return default


def normalize_relation_type(value: Any, default: str = "dating") -> str:
    """规范化联系人关系类型；非法或空值回退到 default（默认 dating）。"""
    fallback = default if default in RELATION_TYPES else "dating"
    if not isinstance(value, str):
        return fallback
    norm = value.strip().lower()
    return norm if norm in RELATION_TYPES else fallback


def is_valid_iso_date(value: Any) -> bool:
    """严格校验 YYYY-MM-DD 格式及真实日历日期（不自动 strip，拒绝尾部换行与非法日期）。"""
    if not isinstance(value, str):
        return False
    if not _ISO_DATE_RE.fullmatch(value):
        return False
    try:
        dt.date.fromisoformat(value)
    except ValueError:
        return False
    return True


def normalize_iso_date(value: Any) -> str:
    """去除首尾空白后校验 YYYY-MM-DD；非法输入返回空串。"""
    if not isinstance(value, str):
        return ""
    s = value.strip()
    return s if is_valid_iso_date(s) else ""


def generate_open_loop_id(now_ts: Any = None) -> str:
    """生成开环事件稳定 ID（格式：lp_<毫秒>_<6位十六进制>）；非法或非正时间戳回退当前时间。"""
    ts = _safe_float(now_ts, 0.0) if now_ts is not None else 0.0
    if ts <= 0 or ts >= 1e13:
        ts = time.time()
    ms = int(ts * 1000)
    return f"lp_{ms}_{uuid.uuid4().hex[:6]}"


@dataclass
class PendingBatch:
    """单个联系人的防抖攒批消息队列条目。"""

    wxid: str
    label: str
    first_at: float
    due_at: float
    messages: list[dict[str, Any]] = field(default_factory=list)
    max_seq: int = 0
    status: str = "waiting"

    def to_dict(self) -> dict[str, Any]:
        return {
            "wxid": self.wxid,
            "label": self.label,
            "first_at": self.first_at,
            "due_at": self.due_at,
            "messages": copy.deepcopy(self.messages),
            "max_seq": self.max_seq,
            "status": self.status,
        }

    @classmethod
    def from_dict(cls, data: Any) -> PendingBatch:
        src = data if isinstance(data, Mapping) else {}
        raw_msgs = src.get("messages")
        msgs = [copy.deepcopy(m) for m in raw_msgs if isinstance(m, dict)] if isinstance(raw_msgs, list) else []
        return cls(
            wxid=str(src.get("wxid") or ""),
            label=str(src.get("label") or ""),
            first_at=_safe_float(src.get("first_at"), 0.0),
            due_at=_safe_float(src.get("due_at"), 0.0),
            messages=msgs,
            max_seq=_safe_int(src.get("max_seq"), 0),
            status=str(src.get("status") or "waiting"),
        )


@dataclass
class DraftRecord:
    """确认模式待审草稿记录（同时覆盖文本、配图、防串线快照与微调指令）。"""

    wxid: str
    label: str = ""
    text: str = ""
    draft_id: str = ""
    trigger_type: str = "reply"
    is_proactive: bool = False
    replies: list[str] = field(default_factory=list)
    strategy: str = ""
    photo_action: str = "none"
    matched_real_photo: str = ""
    photo_path: str = ""
    photo_kind: str = ""
    kind: str = "reply"
    instruction: str = ""
    avoid_replies: list[str] = field(default_factory=list)
    last_inbound_seq: int = 0
    last_inbound_id: int = 0
    decision_id: int = 0
    model_used: str = ""
    latency_ms: int = 0
    source_batch: list[dict[str, Any]] = field(default_factory=list)
    status: str = "pending"
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "wxid": self.wxid,
            "label": self.label,
            "text": self.text,
            "draft_id": self.draft_id,
            "trigger_type": self.trigger_type,
            "is_proactive": self.is_proactive,
            "replies": copy.deepcopy(self.replies),
            "strategy": self.strategy,
            "photo_action": self.photo_action,
            "matched_real_photo": self.matched_real_photo,
            "photo_path": self.photo_path,
            "photo_kind": self.photo_kind,
            "kind": self.kind,
            "instruction": self.instruction,
            "avoid_replies": copy.deepcopy(self.avoid_replies),
            "last_inbound_seq": self.last_inbound_seq,
            "last_inbound_id": self.last_inbound_id,
            "decision_id": self.decision_id,
            "model_used": self.model_used,
            "latency_ms": self.latency_ms,
            "source_batch": copy.deepcopy(self.source_batch),
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Any) -> DraftRecord:
        src = data if isinstance(data, Mapping) else {}
        raw_replies = src.get("replies")
        raw_avoid = src.get("avoid_replies")
        raw_batch = src.get("source_batch")
        kind = str(src.get("kind") or "reply")
        # 若显式传入 is_proactive（含 False 或字符串 "false"），保留显式意图以保证往返一致
        if "is_proactive" in src and src.get("is_proactive") is not None:
            is_proactive = _to_bool(src.get("is_proactive"), kind == "proactive")
        else:
            is_proactive = kind == "proactive"
        return cls(
            wxid=str(src.get("wxid") or ""),
            label=str(src.get("label") or ""),
            text=str(src.get("text") or ""),
            draft_id=str(src.get("draft_id") or ""),
            trigger_type=str(src.get("trigger_type") or kind or "reply"),
            is_proactive=is_proactive,
            replies=[str(x) for x in raw_replies] if isinstance(raw_replies, list) else [],
            strategy=str(src.get("strategy") or ""),
            photo_action=str(src.get("photo_action") or "none"),
            matched_real_photo=str(src.get("matched_real_photo") or ""),
            photo_path=str(src.get("photo_path") or ""),
            photo_kind=str(src.get("photo_kind") or ""),
            kind=kind,
            instruction=str(src.get("instruction") or ""),
            avoid_replies=[str(x) for x in raw_avoid] if isinstance(raw_avoid, list) else [],
            last_inbound_seq=_safe_int(src.get("last_inbound_seq"), 0),
            last_inbound_id=_safe_int(src.get("last_inbound_id"), 0),
            decision_id=_safe_int(src.get("decision_id"), 0),
            model_used=str(src.get("model_used") or ""),
            latency_ms=_safe_int(src.get("latency_ms"), 0),
            source_batch=[copy.deepcopy(m) for m in raw_batch if isinstance(m, dict)] if isinstance(raw_batch, list) else [],
            status=str(src.get("status") or "pending"),
            created_at=_safe_float(src.get("created_at"), 0.0),
            updated_at=_safe_float(src.get("updated_at"), 0.0),
        )


@dataclass
class OpenLoop:
    """开环跟进事件 DTO（兼容旧版 done 字段与新版 status 状态机；done_at 默认由 Store 维护）。"""

    event: str
    id: str = ""
    due_date: str = ""
    hook: str = ""
    status: str = "open"
    done: bool = False
    source: str = "auto"
    created_at: float = 0.0
    updated_at: float = 0.0
    done_at: float = 0.0
    done_reason: str = ""

    def __post_init__(self) -> None:
        self.event = ("" if self.event is None else str(self.event)).strip()
        self.id = ("" if self.id is None else str(self.id)).strip()
        self.due_date = normalize_iso_date(self.due_date)
        self.hook = ("" if self.hook is None else str(self.hook)).strip()
        self.done_reason = ("" if self.done_reason is None else str(self.done_reason)).strip()
        now = time.time()
        created = _safe_float(self.created_at, 0.0)
        self.created_at = created if 0 < created < 1e13 else now
        updated = _safe_float(self.updated_at, 0.0)
        self.updated_at = updated if 0 < updated < 1e13 else self.created_at
        done_at = _safe_float(self.done_at, 0.0)
        self.done_at = done_at if 0 < done_at < 1e13 else 0.0
        if not self.id:
            self.id = generate_open_loop_id(self.created_at)
        if self.status not in OPEN_LOOP_STATUSES:
            self.status = "done" if self.done else "open"
        elif self.done and self.status == "open":
            self.status = "done"
        self.done = self.status != "open"
        if self.source not in ("auto", "manual", "mcp", "drop_box"):
            self.source = "auto"
        if not self.done:
            self.done_at = 0.0

    def to_dict(self) -> dict[str, Any]:
        return copy.deepcopy(
            {
                "id": self.id,
                "event": self.event,
                "due_date": self.due_date,
                "hook": self.hook,
                "status": self.status,
                "done": self.done,
                "source": self.source,
                "created_at": self.created_at,
                "updated_at": self.updated_at,
                "done_at": self.done_at,
                "done_reason": self.done_reason,
            }
        )

    @classmethod
    def from_dict(cls, data: Any) -> OpenLoop:
        src = data if isinstance(data, Mapping) else {}
        raw_status = str(src.get("status") or "").strip().lower()
        done_flag = _to_bool(src.get("done"), False)
        if raw_status not in OPEN_LOOP_STATUSES:
            raw_status = "done" if done_flag else "open"
        return cls(
            id=str(src.get("id") or "").strip(),
            event="" if src.get("event") is None else str(src.get("event")),
            due_date=str(src.get("due_date") or ""),
            hook=str(src.get("hook") or ""),
            status=raw_status,
            done=done_flag or raw_status != "open",
            source=str(src.get("source") or "auto"),
            created_at=_safe_float(src.get("created_at"), 0.0),
            updated_at=_safe_float(src.get("updated_at"), 0.0),
            done_at=_safe_float(src.get("done_at"), 0.0),
            done_reason=str(src.get("done_reason") or "").strip(),
        )
