"""单轮决策后置校验管道：模型输出 schema 防御性规范化与安全边界收口。"""
from __future__ import annotations

from typing import Any

from twin.models import ESCALATE_KINDS, PURSUIT_STAGES, TIERS, ZONES, _safe_float, _safe_int


def validate_model_plan(plan: Any, contact: dict[str, Any]) -> dict[str, Any]:
    """对 LLM 返回的 JSON plan 做严格类型与枚举校验，防止畸形字段或 Prompt Injection 篡改状态。"""
    src = plan if isinstance(plan, dict) else {}
    raw_replies = src.get("replies")
    replies = [str(x).strip() for x in raw_replies if str(x or "").strip()] if isinstance(raw_replies, list) else []

    esc_raw = src.get("escalate")
    esc = esc_raw if isinstance(esc_raw, dict) else {}
    esc_kind = str(esc.get("kind") or "").strip()
    if esc_kind and esc_kind not in ESCALATE_KINDS:
        esc_kind = "invite_meet_relation"

    photo_raw = src.get("photo")
    photo = photo_raw if isinstance(photo_raw, dict) else {}
    photo_action = str(photo.get("action") or "none").strip().lower()
    if photo_action not in ("none", "use_real", "generate"):
        photo_action = "none"

    patch_raw = src.get("profile_patch")
    patch: dict[str, Any] = dict(patch_raw) if isinstance(patch_raw, dict) else {}
    if "pursuit_stage" in patch and str(patch.get("pursuit_stage") or "") not in PURSUIT_STAGES:
        patch["pursuit_stage"] = contact.get("pursuit_stage") or "icebreak"
    if "heat_score" in patch:
        # 单轮最大热度变化钳制在 ±15，防止 Prompt Injection 瞬间把热度拉满或清零
        old_heat = _safe_int(contact.get("heat_score"), 50)
        new_heat = _safe_int(patch.get("heat_score"), old_heat)
        patch["heat_score"] = max(0, min(100, max(old_heat - 15, min(old_heat + 15, new_heat))))
    if "add_open_loops" in patch and not isinstance(patch["add_open_loops"], list):
        patch["add_open_loops"] = []
    if "complete_open_loops" in patch and not isinstance(patch["complete_open_loops"], list):
        patch["complete_open_loops"] = []
    if "add_preferences" in patch and not isinstance(patch["add_preferences"], list):
        patch["add_preferences"] = []

    zone = str(src.get("zone") or contact.get("zone") or "insufficient_evidence").strip()
    if zone not in ZONES:
        zone = str(contact.get("zone") or "insufficient_evidence")
    tier = str(src.get("tier") or contact.get("tier") or "keep").strip()
    if tier not in TIERS:
        tier = str(contact.get("tier") or "keep")

    raw_signals = src.get("new_signals")
    signals = raw_signals if isinstance(raw_signals, list) else []

    # 安全收敛：禁止单轮回复的模型输出擅自把其他联系人提档为 push（防跨会话注入污染）
    safe_others: list[dict[str, Any]] = []
    raw_others = src.get("others_adjust")
    if isinstance(raw_others, list):
        for adj in raw_others[:5]:
            if not isinstance(adj, dict) or not adj.get("wxid"):
                continue
            adj_tier = str(adj.get("tier") or "").strip()
            if adj_tier not in ("keep", "down"):
                continue
            safe_others.append({
                "wxid": str(adj["wxid"]).strip(),
                "tier": adj_tier,
                "reason": str(adj.get("reason") or "")[:100],
            })

    return {
        "strategy": str(src.get("strategy") or "").strip()[:40],
        "situation_note": str(src.get("situation_note") or "").strip()[:100],
        "replies": replies,
        "draft_for_owner": str(src.get("draft_for_owner") or "").strip(),
        "photo": {
            "action": photo_action,
            "category": str(photo.get("category") or "").strip().lower(),
            "tag_or_prompt": str(photo.get("tag_or_prompt") or "").strip()[:240],
        },
        "today_anchor": str(src.get("today_anchor") or "").strip()[:120],
        "missing_fact_question": str(src.get("missing_fact_question") or "").strip()[:160],
        "escalate": {
            "needed": bool(esc.get("needed")),
            "kind": esc_kind,
            "reason": str(esc.get("reason") or "").strip()[:200],
        },
        "profile_patch": patch,
        "new_signals": signals[:10],
        "zone": zone,
        "tier": tier,
        "next_proactive_hours": _safe_float(src.get("next_proactive_hours"), 36.0),
        "others_adjust": safe_others,
    }
