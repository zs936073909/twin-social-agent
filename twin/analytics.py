"""量化亲密关系行为遥测引擎 (Quantitative Dyadic Social Telemetry Engine) v6。

完全基于单人微信真实消息时间戳与文本特征的确定性数学建模（零大模型幻觉、可复现、可用于科研论文评估）：
1. Reciprocity Index (RI, 0~100): 双向投入对等指数（综合字数比与消息条数比）
2. Latency Symmetry Score (LSS, 0~100): 响应延迟对称度（过滤过夜 >8h 间隔，对比双方中位回复速度）
3. Curiosity & Warmth Index (CWI, 0~100): 好奇心与情绪热度（对方主动提问率 + 正向情绪词/笑声密度 + 连发分享率）
4. Initiation Balance (IB, 0~100): 主动发起平衡度（沉默 >6h 后谁先破冰）
5. Momentum Slope (升温 / 稳定 / 降温): 近 7 天与前期互动强度的变化斜率
6. 五维雷达分 (attraction, comfort, reciprocity, timing, tension) + 基准等级 (S/A/B/C/D) + 线下邀约成熟度 (0~100%)
"""
from __future__ import annotations

import math
import re
import statistics
import time
from typing import Any

QUESTION_RE = re.compile(r"[?？]|(吗|呢|么|啥|哪|怎么|为啥|干嘛|几点|推荐|好吃吗|去哪|喜欢)[?？!！。~]*$")
WARM_RE = re.compile(r"(哈哈|嘿嘿|嘻嘻|哈哈哈哈|笑死|好可爱|太绝了|哇|赞|厉害|喜欢|开心|期待|下次|一起|想吃|想去|超棒|不错|好玩|确实|太懂)")
COLD_EXACT = {"嗯", "哦", "噢", "行", "好", "好的", "嗯嗯", "哦哦", "呵呵", "知道了", "随便", "还好", "忙"}
MIN_SAMPLE_MESSAGES = 10


def compute_contact_telemetry(contact: dict[str, Any], messages: list[dict[str, Any]]) -> dict[str, Any]:
    """从单个联系人的真实消息列表计算全部客观量化遥测指标（绝对单人隔离）。"""
    msgs = sorted(messages or [], key=lambda m: (float(m.get("created_at") or 0), int(m.get("id") or 0)))
    her_msgs = [m for m in msgs if m.get("direction") == "in"]
    my_msgs = [m for m in msgs if m.get("direction") in ("out_twin", "out_owner")]

    n_her = len(her_msgs)
    n_my = len(my_msgs)
    n_tot = n_her + n_my

    her_lens = [len(str(m.get("content") or "").strip()) for m in her_msgs if str(m.get("content") or "").strip()]
    my_lens = [len(str(m.get("content") or "").strip()) for m in my_msgs if str(m.get("content") or "").strip()]
    her_avg_len = round(sum(her_lens) / max(1, len(her_lens)), 1)
    my_avg_len = round(sum(my_lens) / max(1, len(my_lens)), 1)

    # 1. Reciprocity Index (RI): 字数对等 + 条数对等
    if n_tot < 2:
        ri = 50
    else:
        len_ratio = (her_avg_len + 2.0) / (my_avg_len + 2.0)
        cnt_ratio = (n_her + 1.0) / (n_my + 1.0)
        # 对称区间 0.65~1.5 为高分，若对方远大于我(>1.0)则对追求方极佳
        len_score = min(100.0, 50.0 * math.sqrt(max(0.05, len_ratio)))
        cnt_score = min(100.0, 50.0 * math.sqrt(max(0.05, cnt_ratio)))
        ri = int(round(max(5.0, min(100.0, 0.55 * len_score + 0.45 * cnt_score))))

    # 2. Latency Symmetry Score (LSS): 双方有效回合回复延迟中位数（忽略 >8h 过夜/新会话间隔）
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
        # 对方回复比我快或相当 -> 高分；对方慢我 5 倍以上 -> 低分
        ratio = (my_med_min + 2.0) / (her_med_min + 2.0)
        lss = int(round(max(10.0, min(100.0, 58.0 + 28.0 * math.log2(max(0.1, ratio))))))
    elif her_med_min is not None:
        lss = int(round(max(20.0, min(95.0, 92.0 - 12.0 * math.log10(max(1.0, her_med_min))))))
    else:
        lss = 50

    # 3. Curiosity & Warmth Index (CWI)
    q_cnt = 0
    warm_cnt = 0
    cold_cnt = 0
    for m in her_msgs:
        txt = str(m.get("content") or "").strip()
        if not txt:
            continue
        if QUESTION_RE.search(txt):
            q_cnt += 1
        if WARM_RE.search(txt):
            warm_cnt += 1
        if txt in COLD_EXACT or (len(txt) <= 2 and not WARM_RE.search(txt)):
            cold_cnt += 1

    q_rate = round(q_cnt / max(1, n_her), 3)
    warm_rate = round(warm_cnt / max(1, n_her), 3)
    cold_rate = round(cold_cnt / max(1, n_her), 3)
    burst_rate = round(her_bursts / max(1, n_her), 3)
    if n_her == 0:
        cwi = 45
    else:
        raw_cwi = 38.0 + q_rate * 85.0 + warm_rate * 75.0 + burst_rate * 35.0 - cold_rate * 55.0
        cwi = int(round(max(5.0, min(100.0, raw_cwi))))

    # 4. Initiation Balance (IB)
    tot_init = her_inits + my_inits
    ib = int(round((her_inits / tot_init) * 100)) if tot_init > 0 else 50

    # 5. Momentum (近 7 天日均 vs 前 14 天日均，必须按窗口长度归一化后再比较)
    now = time.time()
    her_7d = sum(1 for m in her_msgs if now - float(m.get("created_at") or 0) <= 7 * 86400)
    her_prev = sum(1 for m in her_msgs if 7 * 86400 < now - float(m.get("created_at") or 0) <= 21 * 86400)
    sample_sufficient = n_tot >= MIN_SAMPLE_MESSAGES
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
        ratio = (her_7d / 7.0) / (her_prev / 14.0)
        if ratio >= 1.25:
            momentum = "升温"
            mom_score = 78
        elif ratio <= 0.6:
            momentum = "降温"
            mom_score = 38
        else:
            momentum = "稳定"
            mom_score = 58

    # 6. 五维雷达分与基准评级
    heat = int(contact.get("heat_score") or 50)
    open_loops = [x for x in (contact.get("open_loops") or []) if not x.get("done")]
    stopped = bool(contact.get("stopped"))

    attraction = int(round(max(5, min(100, 0.40 * cwi + 0.30 * ib + 0.30 * heat))))
    comfort = int(round(max(5, min(100, 0.45 * ri + 0.30 * lss + 0.25 * (100 - cold_rate * 100)))))
    reciprocity = ri
    timing = int(round(max(5, min(100, 0.50 * mom_score + 0.30 * lss + (20 if open_loops else 8)))))
    tension = int(round(max(5, min(100, 0.45 * cwi + 0.30 * (100 - abs(ri - 65)) + 0.25 * heat))))

    composite = 0.28 * attraction + 0.22 * comfort + 0.22 * reciprocity + 0.14 * timing + 0.14 * tension
    if stopped or contact.get("zone") == "rejected":
        grade = "D"
        grade_label = "D级 · 建议止损归档"
        invite_pct = 0
    elif composite >= 78 and ri >= 58 and cwi >= 58:
        grade = "S"
        grade_label = "S级 · 高双向黄金窗口"
        invite_pct = min(98, int(round(composite + 8)))
    elif composite >= 64:
        grade = "A"
        grade_label = "A级 · 主攻升温梯队"
        invite_pct = min(85, int(round(composite)))
    elif composite >= 48:
        grade = "B"
        grade_label = "B级 · 需价值拉升与推拉破局"
        invite_pct = max(15, int(round(composite * 0.72)))
    elif composite >= 34:
        grade = "C"
        grade_label = "C级 · 低频保温观察"
        invite_pct = max(5, int(round(composite * 0.45)))
    else:
        grade = "D"
        grade_label = "D级 · 建议止损省精力"
        invite_pct = 5

    if not sample_sufficient:
        invite_pct = min(invite_pct, 20)

    # 规则推导默认归类（未跑 LLM 深度诊断前也能立刻给出高价值客观洞察）
    if stopped or cold_rate >= 0.55:
        default_archetype = "低兴趣客套 / 防御停滞型"
        default_law = "《理性男性》客观阈值止损 × 冷静期抽离法则"
    elif cwi >= 68 and ib >= 45:
        default_archetype = "高响应开放 / 双向绿灯型"
        default_law = "《现代五步吸引法则》Step3~5 双向微投资与顺势邀约"
    elif ri >= 55 and ib < 30 and cwi >= 48:
        default_archetype = "慢热回应型 / 需安全卸刹车"
        default_law = "《做你自己》双重控制模型（先卸防备刹车）× 戈特曼开环记忆"
    elif lss < 40 and cwi >= 50:
        default_archetype = "高价值忙碌 / 情绪张力型"
        default_law = "《情欲与亲密》心理独立性 × 《Models》非需求感生活切片"
    else:
        default_archetype = "观察破冰 / 价值展示期"
        default_law = "《Models》真实切片破冰 × 《影响力》小承诺阶梯"

    return {
        "sample_messages": n_tot,
        "her_messages": n_her,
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
