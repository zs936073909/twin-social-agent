"""量化亲密关系与社交行为遥测引擎 (v7)。

基于单人微信真实消息时间戳与文本特征的确定性数学建模：
- 共享 ``classify_message_tone`` 判定 warm/cold/neutral（修复短词/爱意词/疑问词误判）；
- 自动排除富媒体占位符（[图片]/[语音]/[消息已撤回] 等），避免稀释真实长度与温度统计；
- 支持 ``relation_type``（dating/friend/work/family）标签适配，不再把所有私聊硬套恋爱评级。
"""
from __future__ import annotations

import math
import re
import statistics
import time
from typing import Any

from twin.models import normalize_relation_type

QUESTION_RE = re.compile(
    r"[?？]|(?<![a-zA-Z0-9])(吗|呢|么|啥|咋|哪|怎么|为啥|干嘛|几点|好吃吗|去哪|在哪|喜欢吗|有空吗|行不行|好不好)[?？!！。~]*$"
)
WARM_RE = re.compile(
    r"(哈哈|嘿嘿|嘻嘻|笑死|好可爱|可爱|太绝了|哇|赞|厉害|喜欢|开心|期待|下次|一起|想吃|想去|超棒|不错|好玩|确实|太懂|"
    r"想你|爱你|抱抱|么么|早安|晚安|好哒|行啊|来吧|走呀|去呀|马上|太好了|辛苦了|加油|谢谢|爱你哦|棒棒|贴心|真好)"
)
COLD_EXACT = {
    "嗯", "哦", "噢", "行", "好", "好的", "嗯嗯", "哦哦", "呵呵",
    "知道了", "随便", "还好", "忙", "在忙", "睡了", "拜", "88", "。","…", "...",
}
_MEDIA_PLACEHOLDER_RE = re.compile(r"^\[(?:图片|表情|语音|视频|文件|链接|小程序|位置|通话|红包|转账|合并转发|名片|消息已撤回|系统消息)[^\]]*\]$")
_RECALLED_RE = re.compile(r"^\[(?:消息已撤回|已撤回)\]$")
MIN_SAMPLE_MESSAGES = 10


def is_media_placeholder(text: str) -> bool:
    s = (text or "").strip()
    return bool(not s or _MEDIA_PLACEHOLDER_RE.match(s) or _RECALLED_RE.match(s))


def classify_message_tone(text: str) -> str:
    """共享单句情绪温度分类（warm / cold / neutral），消除短词误判。"""
    s = (text or "").strip()
    if is_media_placeholder(s):
        return "neutral"
    if WARM_RE.search(s):
        return "warm"
    stripped_punct = s.strip("。！？!?,.，、~～… ")
    if not stripped_punct or s in COLD_EXACT or stripped_punct in COLD_EXACT:
        return "cold"
    if len(stripped_punct) == 1 and stripped_punct in {"嗯", "哦", "噢", "行", "好", "呵", "哈", "呃", "额", "忙", "睡"}:
        return "cold"
    return "neutral"


def _relation_copy(rel: str, grade: str, cold_rate: float, cwi: int, ri: int, ib: int, lss: int, stopped: bool) -> tuple[str, str, str]:
    """按关系类型生成贴切的评级文案、归类标签与法则建议。"""
    if rel == "work":
        labels = {
            "S": "S级 · 高效紧密协作", "A": "A级 · 响应顺畅可靠",
            "B": "B级 · 常规事务沟通", "C": "C级 · 低频待跟进", "D": "D级 · 暂停/失联",
        }
        return labels.get(grade, "B级 · 常规事务沟通"), "工作协作 / 事务对接型", "清晰结论先行 × 确认交付节点"
    if rel == "family":
        labels = {
            "S": "S级 · 亲近热络", "A": "A级 · 日常关心顺畅",
            "B": "B级 · 常规报平安", "C": "C级 · 建议适度问候", "D": "D级 · 久未联系",
        }
        return labels.get(grade, "B级 · 常规报平安"), "家人长辈 / 亲情关怀型", "简短温暖报平安 × 关注作息健康"
    if rel == "friend":
        labels = {
            "S": "S级 · 铁杆同频好友", "A": "A级 · 互动积极好友",
            "B": "B级 · 日常泛交朋友", "C": "C级 · 低频点赞之交", "D": "D级 · 淡出/暂停",
        }
        return labels.get(grade, "B级 · 日常泛交朋友"), "日常朋友 / 轻松同频型", "自然分享见闻 × 零压力互助"

    # 默认 dating
    labels = {
        "S": "S级 · 高双向黄金窗口", "A": "A级 · 主攻升温梯队",
        "B": "B级 · 需价值拉升与推拉破局", "C": "C级 · 低频保温观察",
        "D": "D级 · 建议止损归档" if stopped else "D级 · 建议止损省精力",
    }
    if stopped or cold_rate >= 0.55:
        arch, law = "低兴趣客套 / 防御停滞型", "《理性男性》客观阈值止损 × 冷静期抽离法则"
    elif cwi >= 68 and ib >= 45:
        arch, law = "高响应开放 / 双向绿灯型", "《现代五步吸引法则》Step3~5 双向微投资与顺势邀约"
    elif ri >= 55 and ib < 30 and cwi >= 48:
        arch, law = "慢热回应型 / 需安全卸刹车", "《做你自己》双重控制模型（先卸防备刹车）× 戈特曼开环记忆"
    elif lss < 40 and cwi >= 50:
        arch, law = "高价值忙碌 / 情绪张力型", "《情欲与亲密》心理独立性 × 《Models》非需求感生活切片"
    else:
        arch, law = "观察破冰 / 价值展示期", "《Models》真实切片破冰 × 《影响力》小承诺阶梯"
    return labels.get(grade, "B级 · 需价值拉升与推拉破局"), arch, law


def compute_contact_telemetry(contact: dict[str, Any], messages: list[dict[str, Any]]) -> dict[str, Any]:
    """从单个联系人的真实消息列表计算全部客观量化遥测指标（绝对单人隔离）。"""
    rel = normalize_relation_type(contact.get("relation_type"))
    msgs = [
        m for m in sorted(messages or [], key=lambda x: (float(x.get("created_at") or 0), int(x.get("id") or 0)))
        if not m.get("is_recalled") and not _RECALLED_RE.match(str(m.get("content") or "").strip())
    ]
    her_msgs = [m for m in msgs if m.get("direction") == "in"]
    my_msgs = [m for m in msgs if m.get("direction") in ("out_twin", "out_owner")]

    her_text_msgs = [m for m in her_msgs if not is_media_placeholder(str(m.get("content") or ""))]
    my_text_msgs = [m for m in my_msgs if not is_media_placeholder(str(m.get("content") or ""))]

    n_her = len(her_msgs)
    n_my = len(my_msgs)
    n_tot = n_her + n_my
    n_her_txt = len(her_text_msgs)

    her_lens = [len(str(m.get("content") or "").strip()) for m in her_text_msgs]
    my_lens = [len(str(m.get("content") or "").strip()) for m in my_text_msgs]
    her_avg_len = round(sum(her_lens) / max(1, len(her_lens)), 1)
    my_avg_len = round(sum(my_lens) / max(1, len(my_lens)), 1)

    # 1. Reciprocity Index (RI)
    if n_tot < 2:
        ri = 50
    else:
        len_ratio = (her_avg_len + 2.0) / (my_avg_len + 2.0)
        cnt_ratio = (n_her + 1.0) / (n_my + 1.0)
        len_score = min(100.0, 50.0 * math.sqrt(max(0.05, len_ratio)))
        cnt_score = min(100.0, 50.0 * math.sqrt(max(0.05, cnt_ratio)))
        ri = round(max(5.0, min(100.0, 0.55 * len_score + 0.45 * cnt_score)))

    # 2. Latency Symmetry Score (LSS) & Initiation Balance (IB)
    her_delays_min: list[float] = []
    my_delays_min: list[float] = []
    her_inits = 0
    my_inits = 0
    her_bursts = 0
    prev_dir = ""
    prev_ts = 0.0

    for m in msgs:
        d = "her" if m.get("direction") == "in" else "me"
        ts = float(m.get("created_at") or 0)
        if prev_ts > 0 and ts > prev_ts:
            gap_s = ts - prev_ts
            if gap_s >= 6 * 3600:
                if d == "her":
                    her_inits += 1
                else:
                    my_inits += 1
            elif d != prev_dir and gap_s <= 8 * 3600:
                if d == "her":
                    her_delays_min.append(gap_s / 60.0)
                else:
                    my_delays_min.append(gap_s / 60.0)
            elif d == "her" and prev_dir == "her" and gap_s <= 180:
                her_bursts += 1
        elif prev_ts == 0:
            if d == "her":
                her_inits += 1
            else:
                my_inits += 1
        prev_dir = d
        prev_ts = ts

    her_med_min = round(statistics.median(her_delays_min), 1) if her_delays_min else None
    my_med_min = round(statistics.median(my_delays_min), 1) if my_delays_min else None
    if her_med_min is not None and my_med_min is not None:
        ratio = (my_med_min + 2.0) / (her_med_min + 2.0)
        lss = round(max(10.0, min(100.0, 58.0 + 28.0 * math.log2(max(0.1, ratio)))))
    elif her_med_min is not None:
        lss = round(max(20.0, min(95.0, 92.0 - 12.0 * math.log10(max(1.0, her_med_min)))))
    else:
        lss = 50

    # 3. Curiosity & Warmth Index (CWI)（基于纯文本有效样本，避免媒体占位符误拉低）
    q_cnt = 0
    warm_cnt = 0
    cold_cnt = 0
    for m in her_text_msgs:
        txt = str(m.get("content") or "").strip()
        if not txt:
            continue
        is_q = bool(QUESTION_RE.search(txt))
        tone = classify_message_tone(txt)
        if is_q:
            q_cnt += 1
        if tone == "warm":
            warm_cnt += 1
        elif tone == "cold" and not is_q:
            cold_cnt += 1

    denom = max(1, n_her_txt)
    q_rate = round(q_cnt / denom, 3)
    warm_rate = round(warm_cnt / denom, 3)
    cold_rate = round(cold_cnt / denom, 3)
    burst_rate = round(her_bursts / max(1, n_her), 3)
    if n_her_txt == 0:
        cwi = 45
    else:
        raw_cwi = 38.0 + q_rate * 85.0 + warm_rate * 75.0 + burst_rate * 35.0 - cold_rate * 55.0
        cwi = round(max(5.0, min(100.0, raw_cwi)))

    # 4. Initiation Balance (IB)
    tot_init = her_inits + my_inits
    ib = round((her_inits / tot_init) * 100) if tot_init > 0 else 50

    # 5. Momentum（按窗口天数归一化）
    now = time.time()
    her_7d = sum(1 for m in her_msgs if now - float(m.get("created_at") or 0) <= 7 * 86400)
    her_prev = sum(1 for m in her_msgs if 7 * 86400 < now - float(m.get("created_at") or 0) <= 21 * 86400)
    sample_sufficient = n_tot >= MIN_SAMPLE_MESSAGES and n_her_txt >= 3
    if not sample_sufficient:
        momentum = "数据不足"
        mom_score = 58
    elif her_7d == 0:
        momentum = "降温"
        mom_score = 32
    elif her_prev < 3:
        momentum = "升温" if her_7d >= 4 else "稳定"
        mom_score = 78 if her_7d >= 4 else 58
    else:
        m_ratio = (her_7d / 7.0) / (her_prev / 14.0)
        if m_ratio >= 1.25:
            momentum = "升温"
            mom_score = 78
        elif m_ratio <= 0.6:
            momentum = "降温"
            mom_score = 38
        else:
            momentum = "稳定"
            mom_score = 58

    # 6. 五维雷达分与基准评级
    heat = int(contact.get("heat_score") or 50)
    open_loops = [x for x in (contact.get("open_loops") or []) if not x.get("done")]
    stopped = bool(contact.get("stopped"))

    attraction = round(max(5, min(100, 0.40 * cwi + 0.30 * ib + 0.30 * heat)))
    comfort = round(max(5, min(100, 0.45 * ri + 0.30 * lss + 0.25 * (100 - cold_rate * 100))))
    reciprocity = ri
    timing = round(max(5, min(100, 0.50 * mom_score + 0.30 * lss + (20 if open_loops else 8))))
    tension = round(max(5, min(100, 0.45 * cwi + 0.30 * (100 - abs(ri - 65)) + 0.25 * heat)))

    composite = 0.28 * attraction + 0.22 * comfort + 0.22 * reciprocity + 0.14 * timing + 0.14 * tension
    if stopped or contact.get("zone") == "rejected":
        grade = "D"
        invite_pct = 0
    elif composite >= 78 and ri >= 58 and cwi >= 58:
        grade = "S"
        invite_pct = min(98, round(composite + 8))
    elif composite >= 64:
        grade = "A"
        invite_pct = min(85, round(composite))
    elif composite >= 48:
        grade = "B"
        invite_pct = max(15, round(composite * 0.72))
    elif composite >= 34:
        grade = "C"
        invite_pct = max(5, round(composite * 0.45))
    else:
        grade = "D"
        invite_pct = 5

    if not sample_sufficient:
        invite_pct = min(invite_pct, 20)
    if rel != "dating":
        invite_pct = 0

    grade_label, default_archetype, default_law = _relation_copy(rel, grade, cold_rate, cwi, ri, ib, lss, stopped)

    return {
        "relation_type": rel,
        "sample_messages": n_tot,
        "her_messages": n_her,
        "her_text_messages": n_her_txt,
        "my_messages": n_my,
        "her_avg_len": her_avg_len,
        "my_avg_len": my_avg_len,
        "her_median_reply_min": her_med_min,
        "my_median_reply_min": my_med_min,
        "her_question_rate": q_rate,
        "her_warmth_rate": warm_rate,
        "her_cold_rate": cold_rate,
        "her_initiations": her_inits,
        "my_initiations": my_inits,
        "her_msgs_7d": her_7d,
        "her_msgs_prev_14d": her_prev,
        "momentum": momentum,
        "sample_sufficient": sample_sufficient,
        "scores": {
            "reciprocity_index": ri,
            "latency_symmetry": lss,
            "curiosity_warmth": cwi,
            "initiation_balance": ib,
            "composite": round(composite, 1),
        },
        "five_axes": {
            "attraction": attraction,
            "comfort": comfort,
            "reciprocity": reciprocity,
            "timing": timing,
            "tension": tension,
        },
        "baseline_grade": grade,
        "baseline_grade_label": grade_label,
        "invite_readiness_pct": invite_pct,
        "default_archetype": default_archetype,
        "default_law": default_law,
        "open_loops_count": len(open_loops),
    }
