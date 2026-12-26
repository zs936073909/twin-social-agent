"""共享领域模型、枚举常量与轻量数据校验工具。"""
from __future__ import annotations

import datetime as dt
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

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

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def normalize_relation_type(value: Any, default: str = "dating") -> str:
    """规范化联系人关系类型；非法或空值回退到 default（默认 dating）。"""
    fallback = default if default in RELATION_TYPES else "dating"
    if not isinstance(value, str):
        return fallback
    norm = value.strip().lower()
    return norm if norm in RELATION_TYPES else fallback


def is_valid_iso_date(value: Any) -> bool:
    """严格校验 YYYY-MM-DD 格式及真实日历日期（拒绝如 '!' 或 '2026-02-30'）。"""
    if not isinstance(value, str):
        return False
    s = value.strip()
    if not _ISO_DATE_RE.match(s):
        return False
    try:
        dt.date.fromisoformat(s)
    except ValueError:
        return False
    return True


def normalize_iso_date(value: Any) -> str:
    """返回合法的 YYYY-MM-DD 字符串；非法输入返回空串。"""
    if not is_valid_iso_date(value):
        return ""
    return str(value).strip()


def generate_open_loop_id(now_ts: float | None = None) -> str:
    """生成开环事件稳定 ID（格式：lp_<毫秒>_<6位十六进制>）。"""
    ms = int((time.time() if now_ts is None else now_ts) * 1000)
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
            "messages": [dict(m) for m in self.messages],
            "max_seq": self.max_seq,
            "status": self.status,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PendingBatch:
        raw_msgs = data.get("messages")
        msgs = [dict(m) for m in raw_msgs if isinstance(m, dict)] if isinstance(raw_msgs, list) else []
        return cls(
            wxid=str(data.get("wxid") or ""),
            label=str(data.get("label") or ""),
            first_at=float(data.get("first_at") or 0.0),
            due_at=float(data.get("due_at") or 0.0),
            messages=msgs,
            max_seq=int(data.get("max_seq") or 0),
            status=str(data.get("status") or "waiting"),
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
            "replies": list(self.replies),
            "strategy": self.strategy,
            "photo_action": self.photo_action,
            "matched_real_photo": self.matched_real_photo,
            "photo_path": self.photo_path,
            "photo_kind": self.photo_kind,
            "kind": self.kind,
            "instruction": self.instruction,
            "avoid_replies": list(self.avoid_replies),
            "last_inbound_seq": self.last_inbound_seq,
            "last_inbound_id": self.last_inbound_id,
            "decision_id": self.decision_id,
            "model_used": self.model_used,
            "latency_ms": self.latency_ms,
            "source_batch": [dict(m) for m in self.source_batch],
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DraftRecord:
        raw_replies = data.get("replies")
        raw_avoid = data.get("avoid_replies")
        raw_batch = data.get("source_batch")
        return cls(
            wxid=str(data.get("wxid") or ""),
            label=str(data.get("label") or ""),
            text=str(data.get("text") or ""),
            draft_id=str(data.get("draft_id") or ""),
            trigger_type=str(data.get("trigger_type") or data.get("kind") or "reply"),
            is_proactive=bool(data.get("is_proactive") or data.get("kind") == "proactive"),
            replies=[str(x) for x in raw_replies] if isinstance(raw_replies, list) else [],
            strategy=str(data.get("strategy") or ""),
            photo_action=str(data.get("photo_action") or "none"),
            matched_real_photo=str(data.get("matched_real_photo") or ""),
            photo_path=str(data.get("photo_path") or ""),
            photo_kind=str(data.get("photo_kind") or ""),
            kind=str(data.get("kind") or "reply"),
            instruction=str(data.get("instruction") or ""),
            avoid_replies=[str(x) for x in raw_avoid] if isinstance(raw_avoid, list) else [],
            last_inbound_seq=int(data.get("last_inbound_seq") or 0),
            last_inbound_id=int(data.get("last_inbound_id") or 0),
            decision_id=int(data.get("decision_id") or 0),
            model_used=str(data.get("model_used") or ""),
            latency_ms=int(data.get("latency_ms") or 0),
            source_batch=[dict(m) for m in raw_batch if isinstance(m, dict)] if isinstance(raw_batch, list) else [],
            status=str(data.get("status") or "pending"),
            created_at=float(data.get("created_at") or 0.0),
            updated_at=float(data.get("updated_at") or 0.0),
        )


@dataclass
class OpenLoop:
    """开环跟进事件 DTO（兼容旧版 done 字段与新版 status 状态机）。"""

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
        self.event = (self.event or "").strip()
        if not self.id:
            self.id = generate_open_loop_id(self.created_at or None)
        self.due_date = normalize_iso_date(self.due_date)
        self.hook = (self.hook or "").strip()
        if self.status not in OPEN_LOOP_STATUSES:
            self.status = "done" if self.done else "open"
        elif self.done and self.status == "open":
            self.status = "done"
        self.done = self.status != "open"
        if self.source not in ("auto", "manual", "mcp"):
            self.source = "auto"
        now = time.time()
        if self.created_at <= 0:
            self.created_at = now
        if self.updated_at <= 0:
            self.updated_at = self.created_at
        if not self.done:
            self.done_at = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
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

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> OpenLoop:
        raw_status = str(data.get("status") or "").strip().lower()
        done_flag = bool(data.get("done"))
        if raw_status not in OPEN_LOOP_STATUSES:
            raw_status = "done" if done_flag else "open"
        return cls(
            id=str(data.get("id") or "").strip(),
            event=str(data.get("event") or ""),
            due_date=str(data.get("due_date") or ""),
            hook=str(data.get("hook") or ""),
            status=raw_status,
            done=done_flag or raw_status != "open",
            source=str(data.get("source") or "auto"),
            created_at=float(data.get("created_at") or 0.0),
            updated_at=float(data.get("updated_at") or 0.0),
            done_at=float(data.get("done_at") or 0.0),
            done_reason=str(data.get("done_reason") or "").strip(),
        )
