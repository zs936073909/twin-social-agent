"""从本机已解密微信数据库抽取「我本人」真实说话风格（长度、连发习惯、标点、口头禅、短句样本）。

只提取你自己在私聊里发出的普通短句，脱敏手机号/微信号/网址/长数字，不硬编码虚假人设。
"""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from statistics import median

from .config import DATA

STYLE_FILE = DATA / "style_profile.json"
FILLER_CANDIDATES = [
    "哈哈", "哈哈哈", "笑死", "确实", "居然", "感觉", "行", "好家伙", "还行",
    "真的", "算了", "没事", "差不多", "可以", "卧槽", "唉", "嗯", "噢", "啊", "吧", "呢", "呀",
]
SENSITIVE_RE = re.compile(r"(https?://\S+|\b1[3-9]\d{9}\b|\b\d{5,}\b|wxid_\w+|\[图片.*?\]|\[.*?\]|<msg>)")


def extract_from_wechat_db(
    db,
    max_sessions: int = 18,
    per_session: int = 80,
    whitelist_wxids: set[str] | None = None,
) -> dict:
    """抽取本人说话风格。传入 whitelist_wxids 时只采样在管联系人会话，避免把无关私聊卷进来。"""
    self_info = db.get_self_info()
    self_wxid = self_info.get("username") or db.wxid
    own_lines: list[str] = []
    burst_lengths: list[int] = []

    scan_limit = 300 if whitelist_wxids else max_sessions * 2
    sessions = db.get_sessions(limit=scan_limit)
    if whitelist_wxids:
        sessions = [s for s in sessions if (s.get("username") or "") in whitelist_wxids]

    for s in sessions[:max_sessions]:
        uname = s.get("username") or ""
        if not uname or "@chatroom" in uname or uname in ("filehelper", "weixin") or uname.startswith("gh_"):
            continue
        try:
            msgs = db.get_messages(uname, limit=per_session)
        except Exception:
            continue
        msgs_chrono = list(reversed(msgs))
        cur_burst = 0
        for m in msgs_chrono:
            is_me = (m.get("sender_username") == self_wxid)
            if is_me and m.get("type") == "文本":
                txt = str(m.get("content") or "").strip()
                if 1 <= len(txt) <= 60 and not SENSITIVE_RE.search(txt):
                    own_lines.append(txt)
                cur_burst += 1
            else:
                if cur_burst > 0:
                    burst_lengths.append(cur_burst)
                    cur_burst = 0
        if cur_burst > 0:
            burst_lengths.append(cur_burst)
        if len(own_lines) >= 240:
            break

    if not own_lines:
        profile = {
            "self_nickname": self_info.get("nick_name", "我"),
            "median_len": 8,
            "p85_len": 16,
            "avg_burst_bubbles": 1.6,
            "period_end_ratio": 0.05,
            "top_fillers": ["哈哈", "居然", "还行"],
            "samples": ["居然", "我还真没了解过", "哈哈确实", "刚忙完", "先看看再说"],
        }
    else:
        lens = sorted(len(x) for x in own_lines)
        p85 = lens[min(len(lens) - 1, int(len(lens) * 0.85))]
        end_period = sum(1 for x in own_lines if x.endswith(("。", "！", "!"))) / len(own_lines)
        fc = Counter()
        for x in own_lines:
            for w in FILLER_CANDIDATES:
                if w in x:
                    fc[w] += 1
        seen: set[str] = set()
        samples: list[str] = []
        for x in own_lines:
            if 2 <= len(x) <= 26 and x not in seen:
                seen.add(x)
                samples.append(x)
            if len(samples) >= 24:
                break
        profile = {
            "self_nickname": self_info.get("nick_name", "我"),
            "sample_size": len(own_lines),
            "median_len": int(median(lens)),
            "p85_len": int(p85),
            "avg_burst_bubbles": round(sum(burst_lengths) / max(len(burst_lengths), 1), 2),
            "period_end_ratio": round(end_period, 3),
            "top_fillers": [w for w, _ in fc.most_common(6)],
            "samples": samples,
        }

    STYLE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STYLE_FILE.write_text(json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8")
    return profile


def load_style(db=None, whitelist_wxids: set[str] | None = None) -> dict:
    if STYLE_FILE.exists():
        try:
            return json.loads(STYLE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    if db is not None:
        try:
            return extract_from_wechat_db(db, whitelist_wxids=whitelist_wxids)
        except Exception:
            pass
    return {
        "self_nickname": "我",
        "median_len": 8,
        "p85_len": 16,
        "avg_burst_bubbles": 1.6,
        "period_end_ratio": 0.04,
        "top_fillers": ["居然", "哈哈", "确实"],
        "samples": ["居然", "我还真没了解过", "刚看到"],
    }
