"""代码层硬底线闸门 v2：反话痨单气泡约束、语义冗余去重、主动配额与发言权硬锁、四条底线拦截。"""
from __future__ import annotations

import re
import time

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

FORBIDDEN_IMAGE_WORDS = re.compile(
    r"(自拍|本人|人像|帅哥|美女|男孩|女孩|男人|女人|脸|露脸|全身照|半身照|对镜拍|portrait|selfie|person|human|face|girl|boy|man|woman)",
    re.IGNORECASE,
)


def detect_hard_refusal(texts: list[str]) -> str | None:
    joined = "\n".join(texts)
    m = REFUSAL_RE.search(joined)
    return m.group(0) if m else None


def detect_sustained_coldness(recent_thread: list[dict], unanswered_proactive: int) -> str | None:
    if unanswered_proactive >= 2:
        return f"连续 {unanswered_proactive} 次主动找话题对方未回复"
    inbounds = [m["content"].strip() for m in recent_thread if m.get("direction") == "in"][-4:]
    cold_tokens = {"嗯", "哦", "噢", "好", "行", "呵呵", "。", "…", "...", "在忙", "睡了"}
    if len(inbounds) >= 4 and all(x in cold_tokens or len(x) <= 1 for x in inbounds):
        return f"最近连续 4 条回复极度冷淡敷衍（{' / '.join(inbounds)}）"
    return None


def detect_invite_meet_relation(texts: list[str]) -> str | None:
    joined = "\n".join(texts)
    m = INVITE_MEET_RELATION_RE.search(joined)
    return m.group(0) if m else None


def check_cross_contact_leak(replies: list[str], current_wxid: str, all_contacts: list[dict]) -> str | None:
    joined = "\n".join(replies)
    for c in all_contacts:
        if c["wxid"] == current_wxid:
            continue
        for token in (c.get("label", ""), c.get("nickname", "")):
            token = token.strip()
            if len(token) >= 2 and token in joined:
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
    """计算两条短句的核心实词重叠度（防止‘上午看基金头疼’+‘基金先不看了’式话痨冗余）。"""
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
    """反轰炸与反冗余硬裁剪：
    1. 主动找话题（is_proactive=True）硬上限 1 条气泡！一句话说完绝不连发。
    2. 日常被动回复默认 1 条气泡；仅当对方连发多条或长句提问（总字数>22）时最多允许 2 条，永远禁止 >=3 条！
    3. 第二条若与第一条核心实词重叠度 >= 0.30，或与最近已发内容同义重复，直接砍掉。
    """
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
    """代码层判定当前时刻是否允许对该对象自动发起主动消息。"""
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


# 兼容旧名导入
sanitize_Replies = sanitize_and_cap_replies


# 过滤掉模型顺手写的“无人物/不含人脸/不要自拍”等正面安全否定句，避免误伤底线拦截
SAFE_NEGATION_RE = re.compile(
    r"(?:无|没有|不含|不要出现|严禁出现|不包含|排除|切勿出现)(?:任何)?(?:(?:人物|人像|人脸|自拍|路人|行人|手部|全身|脸部|镜面自拍|person|people|human|face|selfie)[、，,和与或/\s]*)+",
    re.IGNORECASE,
)


def validate_gen_image_prompt(category: str, prompt: str) -> tuple[bool, str]:
    cat = (category or "").lower().strip()
    if cat not in ("scenery", "landscape", "food", "风景", "美食"):
        return False, f"生图类别「{category}」不在允许范围（仅限风景/美食）"
    raw = (prompt or "").strip()
    checked = SAFE_NEGATION_RE.sub("", raw)
    if FORBIDDEN_IMAGE_WORDS.search(checked):
        return False, "生图描述包含人物/自拍相关词，已按底线拦截"
    safe_prompt = (
        f"{raw}，第一视角手机随手拍，自然真实光线，日常实拍生活质感，"
        "画面中绝对不要出现任何人物、人脸、手部或自拍镜像，无水印无文字"
    )
    return True, safe_prompt
