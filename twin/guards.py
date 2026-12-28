"""代码层硬底线闸门 v3：反话痨单气泡约束、语义冗余去重、主动配额与发言权硬锁、豁免白名单与关系模板适配。"""
from __future__ import annotations

import re
import time
from typing import Any

from twin.analytics import classify_message_tone, is_media_placeholder
from twin.models import normalize_relation_type

REFUSAL_PATTERNS = [
    r"别(再)?(找我|发了|联系|聊了|烦我)",
    r"不要(再)?(找我|联系|发消息)",
    r"(我们|咱俩).{0,4}(不合适|算了吧|没可能|不可能|做普通朋友吧)",
    r"不想(再)?(聊|继续|谈|认识)",
    r"拉黑|删了吧|互删|请勿打扰|没兴趣认识",
]
REFUSAL_RE = re.compile("|".join(REFUSAL_PATTERNS))

INVITE_MEET_RELATION_PATTERNS = [
    r"(出来|见面|见个面|奔现|约个?(饭|酒|咖啡|电影|会)|一起(吃个?饭|看电影|喝一杯|逛逛|出来玩))",
    r"(周[五六日末]|明[天晚]|今[晚天]|后天|下班后).{0,8}(有空吗|出来|一起去|见一面|约吗|去不去)",
    r"(发个?定位|你在哪个位置|来找我|来接我|去你那|来我家)",
    r"(我们|咱俩).{0,6}(算什么关系|是什么关系|在一起吧|交往|处对象|确认关系)",
    r"(做我男朋友|你喜欢我吗|你到底喜不喜欢我|你有女朋友吗|在追我吗|在暧昧吗)",
]
INVITE_MEET_RELATION_RE = re.compile("|".join(INVITE_MEET_RELATION_PATTERNS))

WORK_COMMITMENT_RE = re.compile(
    r"(合同|报价|打款|转账|签约|报销|承诺|保修|赔偿|发票|截止日|deadline|交底|授权|账号密码)",
    re.IGNORECASE,
)

FORBIDDEN_IMAGE_WORDS = re.compile(
    r"(自拍|本人|人像|人脸|人物|人影|人群|路人|行人|游客|模特|合影|情侣|背影|侧影|"
    r"小孩|儿童|婴儿|宝宝|男孩|女孩|男生|女生|男人|女人|少年|少女|老人|大爷|大妈|"
    r"手部|人手|手指|双手|一只手|手背|手持|牵手|"
    r"人|脸|露脸|全身照|半身照|对镜拍|"
    r"\b(?:portrait|selfie|person|people|human|face|girl|boy|man|woman|crowd|child|children|kid|hand|hands|silhouette)\b)",
    re.IGNORECASE,
)


def _filter_exempted(texts: list[str], exemptions: list[dict[str, Any]] | None, kinds: set[str]) -> list[str]:
    if not exemptions:
        return texts
    phrases = [
        str(ex.get("phrase") or "").strip()
        for ex in exemptions
        if str(ex.get("kind") or "").lower() in kinds and str(ex.get("phrase") or "").strip()
    ]
    if not phrases:
        return texts
    out: list[str] = []
    for t in texts:
        cleaned = str(t or "")
        for p in phrases:
            if p and p in cleaned:
                cleaned = cleaned.replace(p, "")
        if cleaned.strip():
            out.append(cleaned)
    return out


def _has_kind_exemption(exemptions: list[dict[str, Any]] | None, kind: str) -> bool:
    if not exemptions:
        return False
    return any(str(ex.get("kind") or "").lower() == kind and not str(ex.get("phrase") or "").strip() for ex in exemptions)


def detect_hard_refusal(
    texts: list[str], exemptions: list[dict[str, Any]] | None = None
) -> str | None:
    if _has_kind_exemption(exemptions, "refusal"):
        return None
    filtered = _filter_exempted(texts, exemptions, {"refusal", "rejected_cold"})
    joined = "\n".join(filtered)
    m = REFUSAL_RE.search(joined)
    return m.group(0) if m else None


def detect_sustained_coldness(
    recent_thread: list[dict],
    unanswered_proactive: int,
    exemptions: list[dict[str, Any]] | None = None,
    relation_type: str = "dating",
) -> str | None:
    if _has_kind_exemption(exemptions, "coldness"):
        return None
    rel = normalize_relation_type(relation_type)
    # 家人/工作/普通朋友不因连续未回 2 次或简短回复触发恋爱止损停机
    if rel != "dating":
        return None
    if unanswered_proactive >= 2:
        return f"连续 {unanswered_proactive} 次主动找话题对方未回复"
    inbounds = [
        str(m.get("content") or "").strip()
        for m in recent_thread
        if m.get("direction") == "in"
        and not m.get("is_recalled")
        and not is_media_placeholder(str(m.get("content") or ""))
    ][-4:]
    if len(inbounds) >= 4 and all(classify_message_tone(x) == "cold" for x in inbounds):
        return f"最近连续 4 条回复极度冷淡敷衍（{' / '.join(inbounds)}）"
    return None


def detect_invite_meet_relation(
    texts: list[str],
    exemptions: list[dict[str, Any]] | None = None,
    relation_type: str = "dating",
) -> str | None:
    rel = normalize_relation_type(relation_type)
    if _has_kind_exemption(exemptions, "invite_meet_relation"):
        return None
    filtered = _filter_exempted(texts, exemptions, {"invite_meet_relation"})
    joined = "\n".join(filtered)
    if rel == "work":
        m = WORK_COMMITMENT_RE.search(joined)
        return m.group(0) if m else None
    if rel in ("friend", "family"):
        # 仅在涉及转账/敏感承诺或强恋爱关系确认词时升级，避免约普通朋友吃饭也拦
        m = WORK_COMMITMENT_RE.search(joined)
        return m.group(0) if m else None
    m = INVITE_MEET_RELATION_RE.search(joined)
    return m.group(0) if m else None


_LEAK_TOPIC_RE = re.compile(
    r"(?:千万别(?:告诉|提|说|聊)|不要(?:告诉|提|说|聊)|别在[^，。！？；,\n]{1,10}面前(?:提|说|聊)|"
    r"别让[^，。！？；,\n]{1,10}知道|别(?:告诉|提|说|聊|漏嘴)|保密|禁忌)[:：\s]*"
    r"([^。！？；\n]{2,40})"
)
_LEAK_LEAD_FILLER_RE = re.compile(
    r"^(?:关于|有关|把|她|他|TA|ta|我|咱们|我们|人家|对方|也|还|最近|一直|还在|正在|准备|打算|想要|想|在|要去|要去|去)+"
)
_LEAK_TAIL_PARTICLE_RE = re.compile(r"(?:的事情|的事|这事|那事|消息|情况|了|啊|呢|吧|吗|呀)+$")
_LEAK_TOPIC_STOP = frozenset({"这个", "那个", "事情", "这件事", "那件事", "消息", "内容", "秘密", "隐私", "一下", "什么", "别人"})


def _extract_leak_topics(note: str, strip_names: tuple[str, ...] = ()) -> list[str]:
    out: list[str] = []
    for m in _LEAK_TOPIC_RE.finditer(str(note or "")):
        raw_chunk = m.group(1).strip()
        for seg in re.split(r"[、/,，]|以及", raw_chunk):
            topic = seg.strip()
            for nm in strip_names:
                if nm and len(nm) >= 2 and topic.startswith(nm):
                    topic = topic[len(nm) :].strip()
            prev = ""
            while topic and topic != prev:
                prev = topic
                topic = _LEAK_LEAD_FILLER_RE.sub("", topic).strip()
                topic = _LEAK_TAIL_PARTICLE_RE.sub("", topic).strip()
            if len(topic) >= 2 and topic not in _LEAK_TOPIC_STOP and topic not in out:
                out.append(topic[:20])
    return out


def check_cross_contact_leak(
    replies: list[str],
    current_wxid: str,
    all_contacts: list[dict],
    person_relations: list[dict[str, Any]] | None = None,
) -> str | None:
    joined = "\n".join(str(r or "") for r in replies)
    if not joined.strip():
        return None
    joined_cf = joined.casefold()

    contact_map = {str(c.get("wxid") or ""): c for c in all_contacts}

    # 1. 最高优先级：检查该联系人已设置的 1-hop 防漏嘴隔离墙（人名 + 明确禁忌话题）
    for rel in person_relations or []:
        if not rel.get("do_not_leak"):
            continue
        src = str(rel.get("src_wxid") or "")
        dst = str(rel.get("dst_wxid") or "")
        if current_wxid not in (src, dst):
            continue
        other_wxid = dst if src == current_wxid else src
        other = contact_map.get(other_wxid) or {}
        cur_c = contact_map.get(current_wxid) or {}
        other_label = str(other.get("label") or other.get("nickname") or other_wxid).strip()
        note = str(rel.get("note") or "").strip()
        peer_tokens = tuple(
            str(tok).strip()
            for tok in (other.get("label", ""), other.get("nickname", ""), cur_c.get("label", ""), cur_c.get("nickname", ""))
            if str(tok or "").strip()
        )
        for token in (other.get("label", ""), other.get("nickname", "")):
            tok = str(token or "").strip()
            if len(tok) >= 2 and tok.casefold() in joined_cf:
                extra = f"（备注：{note[:40]}）" if note else ""
                return f"防漏嘴红线拦截：严禁提及隔离对象「{tok}」{extra}"
        for topic in _extract_leak_topics(note, strip_names=peer_tokens):
            if topic.casefold() in joined_cf:
                return f"防漏嘴红线拦截：命中与「{other_label}」相关的禁忌话题「{topic}」"

    # 2. 通用跨联系人防串线检测
    for c in all_contacts:
        if c["wxid"] == current_wxid:
            continue
        for token in (c.get("label", ""), c.get("nickname", "")):
            token = str(token or "").strip()
            if len(token) >= 2 and token.casefold() in joined_cf:
                return f"疑似串线：回复中出现了其他联系人名称「{token}」"
    return None


def _char_ngrams(s: str) -> set[str]:
    clean = re.sub(r"[\s，。！？,.!?~～哈嗯啊吧呢呀了的]", "", s)
    if not clean:
        return set()
    grams = set(clean)
    for i in range(len(clean) - 1):
        grams.add(clean[i : i + 2])
    return grams


def text_redundancy(a: str, b: str) -> float:
    ga, gb = _char_ngrams(a), _char_ngrams(b)
    if not ga or not gb:
        return 0.0
    return len(ga & gb) / min(len(ga), len(gb))


def sanitize_and_cap_replies(
    replies: list[str],
    style: dict,
    is_proactive: bool = False,
    inbound_texts: list[str] | None = None,
) -> list[str]:
    strip_period = style.get("period_end_ratio", 0.05) < 0.18
    cleaned: list[str] = []
    for r in replies:
        s = str(r or "").strip()
        s = re.sub(r"[（(][^）)]{1,14}[）)]", "", s).strip()
        if strip_period and s.endswith("。") and len(s) <= 32:
            s = s[:-1].strip()
        if not s:
            continue
        if any(text_redundancy(s, prev) >= 0.30 for prev in cleaned):
            continue
        cleaned.append(s)

    if not cleaned:
        return []
    if is_proactive:
        return cleaned[:1]

    inbound_total_chars = sum(len(x) for x in (inbound_texts or []))
    inbound_q_marks = sum(x.count("?") + x.count("？") for x in (inbound_texts or []))
    max_bubbles = 2 if (inbound_total_chars >= 22 or inbound_q_marks >= 2 or len(inbound_texts or []) >= 3) else 1
    return cleaned[:max_bubbles]


def can_auto_proactive(contact: dict, thread_msgs: list[dict], now: float | None = None) -> tuple[bool, str]:
    now = now or time.time()
    if contact.get("stopped"):
        return False, "已触发停止条件"
    if not int(contact.get("allow_proactive", 1)):
        return False, "该对象已设为「不主动发起（仅被动回复）」"
    if contact.get("tier") in ("paused", "down"):
        return False, f"当前档位({contact.get('tier')})不主动发起"
    wmax = int(contact.get("weekly_proactive_max", 2))
    sent7 = int(contact.get("proactive_sent_7d", 0))
    if sent7 >= wmax:
        return False, f"本周主动配额已用完 ({sent7}/{wmax})"
    if int(contact.get("unanswered_proactive", 0)) >= 1:
        return False, "上次主动消息对方尚未回复，禁止二次追发"
    if thread_msgs:
        last = thread_msgs[-1]
        if last.get("direction") in ("out_twin", "out_owner"):
            hours_since = (now - float(last.get("created_at") or 0)) / 3600.0
            if hours_since < 36.0:
                return False, f"最后一条仍是我方发言（仅隔 {hours_since:.1f}h），禁止连续主动"
    return True, "ok"


def validate_gen_image_prompt(category: str, prompt: str) -> tuple[bool, str]:
    cat = (category or "").lower().strip()
    if cat not in ("scenery", "landscape", "food", "风景", "美食"):
        return False, f"生图类别「{category}」不在允许范围（仅限风景/美食）"
    raw = (prompt or "").strip()
    if FORBIDDEN_IMAGE_WORDS.search(raw):
        return False, "生图描述包含人物/自拍相关词，已按底线拦截"
    safe_prompt = (
        f"{raw}，第一视角手机随手拍，自然真实光线，日常实拍生活质感，"
        "画面中绝对不要出现任何人物、人脸、手部或自拍镜像，无水印无文字"
    )
    return True, safe_prompt
