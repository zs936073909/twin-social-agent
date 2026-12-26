"""从本机已解密微信数据库抽取「我本人」真实说话风格（长度、连发习惯、标点、口头禅、短句样本）。

只提取白名单会话里你本人发出的普通短句，复用 ``twin.privacy`` 脱敏手机号/身份证/银行卡/密钥。
"""
from __future__ import annotations

import json
import logging
import re
from collections import Counter
from statistics import median

from twin.config import DATA
from twin.privacy import redact_text

log = logging.getLogger("twin.style")

STYLE_FILE = DATA / "style_profile.json"
FILLER_CANDIDATES = [
    "哈哈", "哈哈哈", "笑死", "确实", "居然", "感觉", "行", "好家伙", "还行",
    "真的", "算了", "没事", "差不多", "可以", "卧槽", "唉", "嗯", "噢", "啊", "吧", "呢", "呀",
]
SENSITIVE_RE = re.compile(r"(https?://\S+|\b1[3-9]\d{9}\b|\b\d{5,}\b|wxid_\w+|\[.*?\]|<msg>)")


def _default_style() -> dict:
    return {
        "self_nickname": "我",
        "sample_count": 0,
        "median_len": 6,
        "p85_len": 14,
        "period_end_ratio": 0.02,
        "question_ratio": 0.2,
        "avg_burst": 1.2,
        "top_fillers": ["哈哈", "居然", "行"],
        "samples": ["行", "刚忙完", "居然还有这种事", "回头试试", "哈哈确实"],
    }


def extract_from_wechat_db(
    db,
    max_sessions: int = 18,
    per_session: int = 80,
    whitelist_wxids: set[str] | None = None,
) -> dict:
    """抽取本人说话风格。

    注意：``whitelist_wxids`` 为 ``None`` 与空集合 ``set()`` 严格区分；
    传入空集合时直接返回默认风格，**绝不退回全库扫描**。
    """
    if whitelist_wxids is not None and len(whitelist_wxids) == 0:
        return _default_style()

    self_info = db.get_self_info()
    self_wxid = self_info.get("username") or db.wxid
    own_lines: list[str] = []
    burst_lengths: list[int] = []

    scan_limit = 300 if whitelist_wxids is not None else max_sessions * 2
    sessions = db.get_sessions(limit=scan_limit)
    if whitelist_wxids is not None:
        sessions = [s for s in sessions if (s.get("username") or "") in whitelist_wxids]

    for s in sessions[:max_sessions]:
        uname = s.get("username") or ""
        if not uname or "@chatroom" in uname or uname in ("filehelper", "weixin") or uname.startswith("gh_"):
            continue
        try:
            msgs = db.get_messages(uname, limit=per_session)
        except Exception as exc:  # noqa: BLE001
            log.warning("抽取会话 %s 说话风格失败：%s", uname, exc)
            continue
        msgs_chrono = list(reversed(msgs))
        cur_burst = 0
        for m in msgs_chrono:
            is_me = m.get("sender_username") == self_wxid
            if is_me and m.get("type") == "文本":
                txt = str(m.get("content") or "").strip()
                if 1 <= len(txt) <= 60 and not SENSITIVE_RE.search(txt):
                    redacted, _v, _h = redact_text(txt, {"mask_email": True, "mask_phone": True, "mask_id_card": True, "mask_bank_card": True, "mask_secret": True})
                    own_lines.append(redacted)
                cur_burst += 1
            else:
                if cur_burst > 0:
                    burst_lengths.append(cur_burst)
                    cur_burst = 0
        if cur_burst > 0:
            burst_lengths.append(cur_burst)

    if not own_lines:
        return _default_style()

    lens = sorted(len(x) for x in own_lines)
    p85_idx = min(len(lens) - 1, int(len(lens) * 0.85))
    period_ratio = sum(1 for x in own_lines if x.endswith("。")) / len(own_lines)
    q_ratio = sum(1 for x in own_lines if x.endswith(("?", "？"))) / len(own_lines)

    filler_cnt: Counter[str] = Counter()
    for line in own_lines:
        for fl in FILLER_CANDIDATES:
            if fl in line:
                filler_cnt[fl] += 1

    samples: list[str] = []
    seen: set[str] = set()
    for x in own_lines:
        if 2 <= len(x) <= 22 and x not in seen:
            seen.add(x)
            samples.append(x)
        if len(samples) >= 20:
            break

    profile = {
        "self_nickname": self_info.get("nick_name") or self_info.get("nickname") or "我",
        "sample_size": len(own_lines),
        "sample_count": len(own_lines),
        "median_len": int(median(lens)),
        "p85_len": int(lens[p85_idx]),
        "period_end_ratio": round(period_ratio, 3),
        "question_ratio": round(q_ratio, 3),
        "avg_burst_bubbles": round(sum(burst_lengths) / max(1, len(burst_lengths)), 2),
        "top_fillers": [k for k, _ in filler_cnt.most_common(6)],
        "samples": samples,
    }
    STYLE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STYLE_FILE.write_text(json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8")
    return profile


def load_style(db=None, whitelist_wxids: set[str] | None = None) -> dict:
    if STYLE_FILE.exists():
        try:
            data = json.loads(STYLE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError, TypeError) as exc:
            log.warning("读取 style_profile.json 失败：%s", exc)
    if db is not None:
        try:
            return extract_from_wechat_db(db, whitelist_wxids=whitelist_wxids)
        except Exception as exc:  # noqa: BLE001
            log.warning("从微信 DB 初始化说话风格失败：%s", exc)
    return _default_style()
