"""微信消息统一清洗与富媒体 XML 安全解析器（问题 #15/#24）。

统一替代此前分散在 engine.py 与 advisor.py 的重复清洗逻辑，支持：
- 撤回消息 ``<revokemsg>`` 与系统撤回提示识别（与 ``parse_rich_message`` 严格一致）；
- 引用回复 ``<refermsg>``（及无 ReDoS 风险的常见纯文本引用格式）；
- 链接 / 文件 / 合并转发 / 小程序 / 位置 / 音视频通话 / 转账红包摘要提取；
- 安全防线：最大 64KB UTF-8 XML 上限、孤立代理项安全降级、``expat`` 硬拒 DTD/实体声明。
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import Any
from xml.parsers import expat

# XML 安全解析上限（64KB UTF-8 字节）
MAX_XML_BYTES = 64 * 1024
# 纯文本引用前缀最大探测长度（避免超长文本无谓扫描）
_PLAIN_QUOTE_PROBE_LIMIT = 512

# 微信已知富媒体根标签集合（本地名小写）
_KNOWN_WX_ROOT_TAGS: frozenset[str] = frozenset(
    {
        "msg",
        "sysmsg",
        "appmsg",
        "voipmsg",
        "location",
        "emoji",
        "img",
        "videomsg",
        "voicemsg",
        "revokemsg",
    }
)

_DANGEROUS_XML_RE = re.compile(r"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
# 锚定起始标签探测（支持可选命名空间前缀与 DOCTYPE 声明，拒绝正文中间模糊子串命中）
_XML_ROOT_START_RE = re.compile(
    r"^(?:<\?xml\b|<!DOCTYPE\b|<!ENTITY\b|<!\[CDATA\[|<(?:[A-Za-z0-9_.-]+:)?(?:msg|sysmsg|appmsg|voipmsg|location|emoji|img|videomsg|voicemsg|revokemsg)(?=[\s>/]))",
    re.IGNORECASE,
)
# 分隔线引用：无重叠字符类避免回溯，允许空回复
_WX_SEPARATOR_QUOTE_RE = re.compile(
    r"^「([^：:\r\n]{1,40})[：:][ \t]*([^」]{1,200})」[ \t]*\r?\n[ \t]*(?:-[ \t]*){6,}\r?\n(.*)$",
    re.DOTALL,
)
_SENDER_PREFIX_RE = re.compile(r"^[A-Za-z0-9_@.-]+:[ \t]*\r?\n")
# 严格系统撤回句式（msg_type 非系统消息/撤回时避免日常问句或“我已撤回”误判）
_STRICT_SYSTEM_REVOKE_RE = re.compile(
    r"^(?:"
    r"(?:你|对方)撤回了一条消息"
    r"|“[^”\r\n]{1,30}”撤回了一条消息"
    r'|\"[^\"\r\n]{1,30}\"撤回了一条消息'
    r"|\[(?:你|对方|[^\]\r\n]{1,30})撤回了一条消息\]"
    r")$"
)

_APPMSG_TYPE_LABELS: dict[str, str] = {
    "5": "链接",
    "6": "文件",
    "19": "合并转发",
    "33": "小程序",
    "36": "小程序",
    "2000": "转账",
    "2001": "红包",
}
_APPMSG_KIND_MAP: dict[str, str] = {
    "5": "link",
    "6": "file",
    "19": "forward",
    "33": "miniprogram",
    "36": "miniprogram",
    "2000": "transfer",
    "2001": "redpacket",
}


def _coerce_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).decode("utf-8", errors="replace")
    return str(value)


def _short(text: str, limit: int = 40) -> str:
    s = re.sub(r"\s+", " ", (text or "")).strip()
    return s if len(s) <= limit else s[:limit] + "…"


def _local_tag(tag: str) -> str:
    """剥离 XML 命名空间/前缀并转小写，确保大小写不敏感匹配。"""
    t = tag or ""
    if "}" in t:
        t = t.rsplit("}", 1)[1]
    elif ":" in t:
        t = t.rsplit(":", 1)[1]
    return t.lower()


class _BlockedXmlError(Exception):
    """XML 含被安全策略硬拒绝的 DTD、实体或外部引用声明。"""


def _lstrip_ws_and_bom(text: str) -> str:
    """线性剥离首部任意交替的空白字符与 UTF-8 BOM（保留尾部换行）。"""
    idx = 0
    n = len(text)
    while idx < n and (text[idx] == "\ufeff" or text[idx].isspace()):
        idx += 1
    return text[idx:] if idx else text


def _is_xml_candidate(text: str) -> bool:
    return bool(_XML_ROOT_START_RE.match(text))


def _strip_optional_sender_prefix(text: str, *, allow_xml_strip: bool = True) -> str:
    if not allow_xml_strip:
        return text
    m = _SENDER_PREFIX_RE.match(text)
    if m:
        rest = text[m.end() :].lstrip()
        if _is_xml_candidate(rest):
            return rest
    return text


def _safe_parse_xml(raw: str) -> tuple[ET.Element | None, str]:
    """使用 expat 安全解析 XML 片段；超 64KB 拒为 oversized，任何 DTD/ENTITY 声明硬拒为 blocked_xml。"""
    try:
        encoded = raw.encode("utf-8")
    except UnicodeEncodeError:
        return None, "invalid_xml"
    if len(encoded) > MAX_XML_BYTES:
        return None, "oversized"

    builder = ET.TreeBuilder()
    parser = expat.ParserCreate("UTF-8")
    parser.buffer_text = True
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)

    def _block(*_args: Any, **_kwargs: Any) -> Any:
        raise _BlockedXmlError("检测到被禁止的 DTD/实体声明")

    parser.StartDoctypeDeclHandler = _block
    parser.EntityDeclHandler = _block
    parser.UnparsedEntityDeclHandler = _block
    parser.NotationDeclHandler = _block
    parser.ElementDeclHandler = _block
    parser.AttlistDeclHandler = _block
    parser.ExternalEntityRefHandler = _block
    parser.StartElementHandler = builder.start
    parser.EndElementHandler = builder.end
    parser.CharacterDataHandler = builder.data

    try:
        parser.Parse(encoded, True)
        root = builder.close()
    except _BlockedXmlError:
        return None, "blocked_xml"
    except (expat.ExpatError, ET.ParseError, AssertionError, UnicodeEncodeError):
        # expat 已将输入判定为畸形 XML，若包含 DTD/ENTITY 声明则升级为 blocked_xml
        # （合法 CDATA 内的 <!DOCTYPE html> 会在 try 中成功返回 ok，不会落入此处）
        if _DANGEROUS_XML_RE.search(raw):
            return None, "blocked_xml"
        return None, "invalid_xml"
    if root is None:
        return None, "invalid_xml"
    return root, "ok"


def _find_child(elem: ET.Element, target: str) -> ET.Element | None:
    tgt = target.lower()
    for child in elem:
        if _local_tag(child.tag) == tgt:
            return child
    return None


def _find_descendant(elem: ET.Element, target: str, *, include_self: bool = True) -> ET.Element | None:
    tgt = target.lower()
    for node in elem.iter():
        if not include_self and node is elem:
            continue
        if _local_tag(node.tag) == tgt:
            return node
    return None


def _find_text(elem: ET.Element, name: str, *, deep: bool = True) -> str:
    node = _find_descendant(elem, name) if deep else _find_child(elem, name)
    if node is None or node.text is None:
        return ""
    return node.text.strip()


def _parse_plain_quote(text: str) -> tuple[str, str, str] | None:
    """线性时间解析「引用 XXX 的消息: ...」纯文本引用，彻底规避正则回溯 ReDoS。"""
    if not text.startswith("引用"):
        return None
    # 先按首个换行（兼容 \r\n、\n 与裸 \r）分离首行与后续回复，避免首行超过 512 字符时丢弃真实回复
    nl_idx = text.find("\n")
    cr_idx = text.find("\r")
    if cr_idx != -1 and (nl_idx == -1 or cr_idx < nl_idx):
        sep_idx = cr_idx
        reply_start = cr_idx + 2 if (cr_idx + 1 < len(text) and text[cr_idx + 1] == "\n") else cr_idx + 1
    elif nl_idx != -1:
        sep_idx = nl_idx
        reply_start = nl_idx + 1
    else:
        sep_idx = -1
        reply_start = len(text)
    raw_first = text[:sep_idx] if sep_idx != -1 else text
    first_line = raw_first[:_PLAIN_QUOTE_PROBE_LIMIT]
    marker_idx = first_line.find("的消息")
    if marker_idx == -1:
        return None
    sender_raw = first_line[2:marker_idx].strip()
    if not sender_raw or len(sender_raw) > 60:
        return None
    after = first_line[marker_idx + 3 :].lstrip(" \t")
    if not after or after[0] not in (":", "："):
        return None
    quoted_raw = after[1:].strip(" \t")
    if not quoted_raw:
        return None
    reply_raw = text[reply_start:].strip() if sep_idx != -1 else ""
    return _short(sender_raw, 20), _short(quoted_raw, 40), reply_raw


def _base_result(kind: str, summary: str, *, text: str = "", msg_type: str = "") -> dict[str, Any]:
    return {
        "kind": kind,
        "summary": summary,
        "text": text,
        "title": "",
        "url": "",
        "ref_sender": "",
        "ref_content": "",
        "revoked": kind == "revoked",
        "xml_blocked": kind in ("oversized", "blocked_xml"),
        "msg_type": msg_type,
    }


def _extract_location_desc(loc: ET.Element) -> str:
    attrs = {str(k).lower(): str(v).strip() for k, v in loc.attrib.items() if v is not None}
    return _short(attrs.get("poiname") or attrs.get("label") or (loc.text or "").strip(), 60)


def _is_plain_text_revoked(text: str, msg_type: str) -> bool:
    s = text.strip()
    if not s:
        return False
    if msg_type in ("系统消息", "撤回"):
        return "撤回了一条消息" in s or "已撤回" in s
    if msg_type.lower() in ("文本", "text"):
        return False
    return bool(_STRICT_SYSTEM_REVOKE_RE.match(s))


def _parse_plain_text(candidate: str, candidate_stripped: str, mt: str) -> dict[str, Any]:
    if _is_plain_text_revoked(candidate_stripped, mt):
        summary = candidate_stripped if candidate_stripped.startswith("[") else f"[{candidate_stripped}]"
        return _base_result("revoked", summary, text=candidate_stripped, msg_type=mt)

    pq = _parse_plain_quote(candidate_stripped)
    if pq is not None:
        sender, quoted, reply = pq
        summary = f"[引用 {sender}「{quoted}」] {reply}".strip()
        res = _base_result("quote", summary, text=reply, msg_type=mt)
        res["ref_sender"] = sender
        res["ref_content"] = quoted
        return res

    # 分隔线引用保留尾部换行，避免 .strip() 抹掉空回复的分隔换行
    wm = _WX_SEPARATOR_QUOTE_RE.match(candidate)
    if wm:
        sender = _short(wm.group(1), 20)
        quoted = _short(wm.group(2), 40)
        reply = (wm.group(3) or "").strip()
        summary = f"[引用 {sender}「{quoted}」] {reply}".strip()
        res = _base_result("quote", summary, text=reply, msg_type=mt)
        res["ref_sender"] = sender
        res["ref_content"] = quoted
        return res

    return _base_result("text", candidate_stripped, text=candidate_stripped, msg_type=mt)


def is_revoked_message(content: Any, msg_type: Any = "") -> bool:
    """判断消息是否为撤回提示（直接复用 ``parse_rich_message`` 结果，消除分歧）。"""
    return bool(parse_rich_message(content, msg_type=msg_type)["revoked"])


def _clean_ref_snippet(raw_ref: str, ref_type: str = "") -> str:
    """清洗引用消息的原文（优先按 ref_type 分派，防止标题含 <img> 等标签被误判）。"""
    s = _strip_optional_sender_prefix(_lstrip_ws_and_bom(_coerce_str(raw_ref)).strip())
    if not s:
        return "[非文本消息]"

    rt = (ref_type or "").strip()
    if rt == "1":
        return _short(s, 40)
    if rt == "3":
        return "[图片]"
    if rt == "34":
        return "[语音]"
    if rt == "43":
        return "[视频]"
    if rt in ("47", "11000"):
        return "[动画表情]"
    if rt == "48":
        if _is_xml_candidate(s):
            root, status = _safe_parse_xml(s)
            if status == "ok" and root is not None:
                loc = _find_descendant(root, "location")
                if loc is not None:
                    desc = _extract_location_desc(loc)
                    return f"[位置] {desc}" if desc else "[位置]"
        return "[位置]"
    if rt == "49":
        if _is_xml_candidate(s) or s.startswith(("<!--", "<?", "<!")):
            root, status = _safe_parse_xml(s)
            if status in ("oversized", "blocked_xml"):
                return "[富媒体]"
            if status == "ok" and root is not None and _local_tag(root.tag) in _KNOWN_WX_ROOT_TAGS:
                found_appmsg = _find_descendant(root, "appmsg")
                appmsg = found_appmsg if found_appmsg is not None else root
                app_type = _find_text(appmsg, "type", deep=False)
                title = _find_text(appmsg, "title", deep=False) or _find_text(appmsg, "title")
                if app_type == "2000":
                    detail = _find_text(appmsg, "des") or title
                    return f"[转账] {_short(detail, 36)}" if detail else "[转账]"
                if app_type == "2001":
                    detail = _find_text(appmsg, "sendertitle") or title
                    return f"[红包] {_short(detail, 36)}" if detail else "[红包]"
                if title:
                    return _short(title, 40)
                if app_type in _APPMSG_TYPE_LABELS:
                    return f"[{_APPMSG_TYPE_LABELS[app_type]}]"
                return "[链接]"
        if _DANGEROUS_XML_RE.search(s):
            return "[富媒体]"
        return _short(s, 40)

    # 未提供或未知 ref_type 时，仅对完整合法的微信 XML 按结构摘要（注释/PI/声明开头亦走 expat 拦截）
    if _is_xml_candidate(s) or s.startswith(("<!--", "<?", "<!")):
        root, status = _safe_parse_xml(s)
        if status in ("oversized", "blocked_xml"):
            return "[富媒体]"
        if status == "ok" and root is not None and _local_tag(root.tag) in _KNOWN_WX_ROOT_TAGS:
            if _find_descendant(root, "revokemsg") is not None:
                return "[撤回的消息]"
            appmsg_node = _find_descendant(root, "appmsg")
            if appmsg_node is not None:
                app_type = _find_text(appmsg_node, "type", deep=False)
                title = _find_text(appmsg_node, "title", deep=False)
                if title:
                    return _short(title, 40)
                if app_type in _APPMSG_TYPE_LABELS:
                    return f"[{_APPMSG_TYPE_LABELS[app_type]}]"
                return "[富媒体]"
            loc = _find_descendant(root, "location")
            if loc is not None:
                desc = _extract_location_desc(loc)
                return f"[位置] {desc}" if desc else "[位置]"
            if _find_descendant(root, "img") is not None:
                return "[图片]"
            if _find_descendant(root, "voicemsg") is not None:
                return "[语音]"
            if _find_descendant(root, "videomsg") is not None:
                return "[视频]"
            if _find_descendant(root, "emoji") is not None:
                return "[动画表情]"
            return "[富媒体]"
    if _DANGEROUS_XML_RE.search(s):
        return "[富媒体]"
    return _short(s, 40)


def _xml_invalid_fallback(candidate: str, mt: str, fallback_label: str) -> dict[str, Any]:
    low = candidate.lower()
    if "<revokemsg" in low:
        return _base_result("revoked", "[对方撤回了一条消息]", msg_type=mt)
    if "<img" in low:
        return _base_result("image", "[图片]", msg_type=mt)
    if "<emoji" in low:
        return _base_result("emoji", "[动画表情]", msg_type=mt)
    if "<videomsg" in low:
        return _base_result("video", "[视频]", msg_type=mt)
    if "<voicemsg" in low:
        return _base_result("voice", "[语音]", msg_type=mt)
    return _base_result("xml_fallback", f"[{fallback_label}]", msg_type=mt)


def parse_rich_message(content: Any, msg_type: Any = "") -> dict[str, Any]:
    """解析微信消息文本或 XML 为结构化摘要字典。"""
    # 兼容前导空白后紧跟 BOM（如 '  \ufeff<msg>...'），同时保留尾部换行以兼容空回复分隔线引用
    leading_trimmed = _lstrip_ws_and_bom(_coerce_str(content))
    raw_stripped = leading_trimmed.strip()
    mt = _coerce_str(msg_type).strip()
    mt_low = mt.lower()
    is_explicit_text = mt_low in ("文本", "text")
    fallback_label = mt or "富媒体"

    if not raw_stripped:
        summary = f"[{mt}]" if mt and not is_explicit_text else ""
        return _base_result("empty", summary, msg_type=mt)

    candidate = _strip_optional_sender_prefix(leading_trimmed, allow_xml_strip=not is_explicit_text)
    candidate_stripped = candidate.strip()

    # 显式文本消息绝不走 XML 富媒体启发式或标签吞没兜底；注释/PI/声明开头与 _clean_ref_snippet 对齐走 expat 校验
    starts_xml_meta = candidate_stripped.startswith(("<!--", "<?", "<!"))
    if is_explicit_text or (not _is_xml_candidate(candidate_stripped) and not starts_xml_meta):
        return _parse_plain_text(candidate, candidate_stripped, mt)

    # XML 安全校验与解析
    root, status = _safe_parse_xml(candidate_stripped)
    if status in ("oversized", "blocked_xml"):
        return _base_result(status, f"[{fallback_label}]", msg_type=mt)

    if root is None or _local_tag(root.tag) not in _KNOWN_WX_ROOT_TAGS:
        # msg_type 为空或仅以普通无恶意注释/PI/声明开头的文本，完整保留原文
        if not mt or (not _is_xml_candidate(candidate_stripped) and starts_xml_meta):
            return _parse_plain_text(candidate, candidate_stripped, mt)
        return _xml_invalid_fallback(candidate_stripped, mt, fallback_label)

    # 1. 撤回消息
    if _find_descendant(root, "revokemsg") is not None:
        replace_msg = _find_text(root, "replacemsg") or "对方撤回了一条消息"
        replace_msg = _short(replace_msg, 60)
        summary = replace_msg if replace_msg.startswith("[") else f"[{replace_msg}]"
        return _base_result("revoked", summary, text=replace_msg, msg_type=mt)

    # 2. appmsg 优先于 location（避免引用消息内嵌 <location> 被抢占）
    appmsg = _find_descendant(root, "appmsg")
    if appmsg is not None:
        app_type = _find_text(appmsg, "type", deep=False)
        title = _short(_find_text(appmsg, "title", deep=False), 80)
        url = _find_text(appmsg, "url", deep=False)
        refer = _find_child(appmsg, "refermsg")

        if app_type == "57" or refer is not None:
            ref_sender = _short(_find_text(refer, "displayname", deep=False), 20) if refer is not None else ""
            ref_type = _find_text(refer, "type", deep=False) if refer is not None else ""
            ref_raw = _find_text(refer, "content", deep=False) if refer is not None else ""
            ref_snippet = _clean_ref_snippet(ref_raw, ref_type)
            who_part = ref_sender if ref_sender else "对方"
            summary = f"[引用 {who_part}「{ref_snippet}」] {title}".strip()
            res = _base_result("quote", summary, text=title, msg_type=mt)
            res["title"] = title
            res["ref_sender"] = ref_sender
            res["ref_content"] = ref_snippet
            return res

        if app_type in _APPMSG_TYPE_LABELS:
            label_cn = _APPMSG_TYPE_LABELS[app_type]
            detail = title
            if app_type == "2000":
                detail = _short(_find_text(appmsg, "des") or title, 80)
            elif app_type == "2001":
                detail = _short(_find_text(appmsg, "sendertitle") or title, 80)
            summary = f"[{label_cn}] {detail}" if detail else f"[{label_cn}]"
            res = _base_result(_APPMSG_KIND_MAP.get(app_type, "appmsg"), summary, text=detail, msg_type=mt)
            res["title"] = detail
            res["url"] = url
            return res

        if title:
            res = _base_result("appmsg", f"[{fallback_label}] {title}", text=title, msg_type=mt)
            res["title"] = title
            res["url"] = url
            return res
        return _base_result("appmsg", f"[{fallback_label}]", msg_type=mt)

    # 3. 位置消息
    loc = _find_descendant(root, "location")
    if loc is not None:
        desc = _extract_location_desc(loc)
        summary = f"[位置] {desc}" if desc else "[位置]"
        res = _base_result("location", summary, text=desc, msg_type=mt)
        res["title"] = desc
        return res

    # 4. 音视频通话
    if _find_descendant(root, "voipmsg") is not None:
        voip_txt = _short(_find_text(root, "msg") or _find_text(root, "des"), 40)
        summary = f"[音视频通话] {voip_txt}" if voip_txt else "[音视频通话]"
        return _base_result("call", summary, text=voip_txt, msg_type=mt)

    # 5. 基础媒体 XML（图片 / 表情 / 视频 / 语音）
    if _find_descendant(root, "img") is not None:
        return _base_result("image", "[图片]", msg_type=mt)
    if _find_descendant(root, "emoji") is not None:
        return _base_result("emoji", "[动画表情]", msg_type=mt)
    if _find_descendant(root, "videomsg") is not None:
        return _base_result("video", "[视频]", msg_type=mt)
    if _find_descendant(root, "voicemsg") is not None:
        return _base_result("voice", "[语音]", msg_type=mt)

    return _base_result("xml_fallback", f"[{fallback_label}]", msg_type=mt)


def clean_wx_content(content: Any, msg_type: Any = "") -> str:
    """将微信原始消息正文清洗为可读文本摘要（供 Prompt、分析与界面展示共用）。"""
    return str(parse_rich_message(content, msg_type=msg_type)["summary"])
