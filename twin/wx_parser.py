"""微信消息统一清洗与富媒体 XML 安全解析器（问题 #15/#24）。

统一替代此前分散在 engine.py 与 advisor.py 的重复清洗逻辑，支持：
- 撤回消息 ``<revokemsg>`` 与系统撤回提示识别；
- 引用回复 ``<refermsg>``（及常见纯文本引用格式）；
- 链接 / 文件 / 合并转发 / 小程序 / 位置 / 音视频通话 / 转账红包摘要提取；
- 安全防线：最大 64KB XML 解析上限 + 拒绝 ``<!DOCTYPE`` / ``<!ENTITY`` 防实体扩展攻击。
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import Any

# XML 安全解析上限（64KB UTF-8 字节）
MAX_XML_BYTES = 64 * 1024

_DANGEROUS_XML_RE = re.compile(r"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_PLAIN_QUOTE_RE = re.compile(r"^引用\s*(.+?)\s*的消息\s*[:：]\s*(.+?)(?:\r?\n+(.*))?$", re.DOTALL)
_WX_SEPARATOR_QUOTE_RE = re.compile(r"^「([^：:\n]{1,40})[：:]\s*(.+?)」\s*\n\s*(?:-\s*){6,}\n(.*)$", re.DOTALL)
_XML_LIKE_PREFIX_RE = re.compile(r"^(?:<\?xml\b|<msg\b|<appmsg\b|<revokemsg\b|<voipmsg\b|<location\b)", re.IGNORECASE)
_XML_MEDIA_HINT_RE = re.compile(r"<(?:img|emoji|videomsg|voicemsg|revokemsg|appmsg|voipmsg|location)\b", re.IGNORECASE)
_SENDER_PREFIX_RE = re.compile(r"^[A-Za-z0-9_@.-]+:\s*\n")

_APPMSG_TYPE_LABELS: dict[str, str] = {
    "5": "链接",
    "6": "文件",
    "19": "合并转发",
    "33": "小程序",
    "36": "小程序",
    "2000": "转账",
    "2001": "红包",
}


def _short(text: str, limit: int = 40) -> str:
    s = re.sub(r"\s+", " ", (text or "")).strip()
    return s if len(s) <= limit else s[:limit] + "…"


def _looks_like_xml(text: str) -> bool:
    return bool(_XML_LIKE_PREFIX_RE.match(text) or _XML_MEDIA_HINT_RE.search(text))


def _strip_optional_sender_prefix(text: str) -> str:
    m = _SENDER_PREFIX_RE.match(text)
    if m and _looks_like_xml(text[m.end() :]):
        return text[m.end() :].strip()
    return text


def _safe_parse_xml(raw: str) -> tuple[ET.Element | None, str]:
    """安全解析 XML 片段；超 64KB 或含 DOCTYPE/ENTITY 时直接拒绝。"""
    if len(raw.encode("utf-8", errors="ignore")) > MAX_XML_BYTES:
        return None, "oversized"
    if _DANGEROUS_XML_RE.search(raw):
        return None, "blocked_xml"
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return None, "invalid_xml"
    return root, "ok"


def _find_text(elem: ET.Element, path: str) -> str:
    node = elem.find(path)
    if node is None or node.text is None:
        return ""
    return node.text.strip()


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


def is_revoked_message(content: str, msg_type: str = "") -> bool:
    """判断消息是否为撤回提示（支持 <revokemsg> XML 与系统消息撤回文本）。"""
    s = (content or "").strip()
    mt = (msg_type or "").strip()
    if "<revokemsg" in s.lower():
        return True
    return bool(("撤回了一条消息" in s or "已撤回" in s) and (mt in ("系统消息", "撤回", "") or s.startswith("[")))


def _clean_ref_snippet(raw_ref: str, ref_type: str = "") -> str:
    """清洗引用消息的原文（防止嵌套 XML 污染摘要或递归过深）。"""
    s = _strip_optional_sender_prefix((raw_ref or "").strip())
    if not s:
        return "[非文本消息]"
    if _looks_like_xml(s):
        if ref_type == "3" or "<img" in s.lower():
            return "[图片]"
        if ref_type == "34" or "<voicemsg" in s.lower():
            return "[语音]"
        if ref_type == "43" or "<videomsg" in s.lower():
            return "[视频]"
        if ref_type in ("47", "11000") or "<emoji" in s.lower():
            return "[动画表情]"
        root, status = _safe_parse_xml(s)
        if status == "ok" and root is not None:
            title = _find_text(root, ".//title")
            if title:
                return _short(title, 40)
        return "[富媒体]"
    return _short(s, 40)


def parse_rich_message(content: str, msg_type: str = "") -> dict[str, Any]:
    """解析微信消息文本或 XML 为结构化摘要字典。"""
    raw = (content or "").strip()
    mt = (msg_type or "").strip()
    fallback_label = mt or "富媒体"

    if not raw:
        summary = f"[{mt}]" if mt and mt != "文本" else ""
        return _base_result("empty", summary, msg_type=mt)

    candidate = _strip_optional_sender_prefix(raw)

    # 非 XML 的纯文本消息（含常见撤回提示与纯文本引用）
    if not _looks_like_xml(candidate):
        if is_revoked_message(candidate, mt):
            summary = candidate if candidate.startswith("[") else f"[{candidate}]"
            return _base_result("revoked", summary, text=candidate, msg_type=mt)
        qm = _PLAIN_QUOTE_RE.match(candidate)
        if qm:
            sender = _short(qm.group(1), 20)
            quoted = _short(qm.group(2), 40)
            reply = (qm.group(3) or "").strip()
            summary = f"[引用 {sender}「{quoted}」] {reply}".strip()
            res = _base_result("quote", summary, text=reply, msg_type=mt)
            res["ref_sender"] = sender
            res["ref_content"] = quoted
            return res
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
        return _base_result("text", candidate, text=candidate, msg_type=mt)

    # XML 安全校验与解析
    root, status = _safe_parse_xml(candidate)
    if status in ("oversized", "blocked_xml"):
        return _base_result(status, f"[{fallback_label}]", msg_type=mt)

    # XML 解析失败时做温和标签识别回退
    if root is None:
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

    root_tag = root.tag.lower()

    # 1. 撤回消息
    if root_tag == "revokemsg" or root.find(".//revokemsg") is not None:
        replace_msg = _find_text(root, ".//replacemsg") or "对方撤回了一条消息"
        replace_msg = _short(replace_msg, 60)
        summary = replace_msg if replace_msg.startswith("[") else f"[{replace_msg}]"
        return _base_result("revoked", summary, text=replace_msg, msg_type=mt)

    # 2. 位置消息
    loc = root if root_tag == "location" else root.find(".//location")
    if loc is not None:
        poiname = (loc.attrib.get("poiname") or "").strip()
        label = (loc.attrib.get("label") or "").strip()
        desc = _short(poiname or label, 60)
        summary = f"[位置] {desc}" if desc else "[位置]"
        res = _base_result("location", summary, text=desc, msg_type=mt)
        res["title"] = desc
        return res

    # 3. 音视频通话
    if root_tag == "voipmsg" or root.find(".//voipmsg") is not None:
        voip_txt = _short(_find_text(root, ".//msg") or _find_text(root, ".//des"), 40)
        summary = f"[音视频通话] {voip_txt}" if voip_txt else "[音视频通话]"
        return _base_result("call", summary, text=voip_txt, msg_type=mt)

    # 4. appmsg（引用回复、链接、文件、合并转发、小程序、转账、红包）
    appmsg = root if root_tag == "appmsg" else root.find(".//appmsg")
    if appmsg is not None:
        app_type = _find_text(appmsg, "type")
        title = _short(_find_text(appmsg, "title"), 80)
        url = _find_text(appmsg, "url")
        refer = appmsg.find("refermsg")

        if app_type == "57" or refer is not None:
            ref_sender = _short(_find_text(refer, "displayname"), 20) if refer is not None else ""
            ref_type = _find_text(refer, "type") if refer is not None else ""
            ref_raw = _find_text(refer, "content") if refer is not None else ""
            ref_snippet = _clean_ref_snippet(ref_raw, ref_type)
            who_part = f"{ref_sender}" if ref_sender else "对方"
            summary = f"[引用 {who_part}「{ref_snippet}」] {title}".strip()
            res = _base_result("quote", summary, text=title, msg_type=mt)
            res["title"] = title
            res["ref_sender"] = ref_sender
            res["ref_content"] = ref_snippet
            return res

        if app_type in _APPMSG_TYPE_LABELS:
            label_cn = _APPMSG_TYPE_LABELS[app_type]
            summary = f"[{label_cn}] {title}" if title else f"[{label_cn}]"
            kind_map = {
                "5": "link",
                "6": "file",
                "19": "forward",
                "33": "miniprogram",
                "36": "miniprogram",
                "2000": "transfer",
                "2001": "redpacket",
            }
            res = _base_result(kind_map.get(app_type, "appmsg"), summary, text=title, msg_type=mt)
            res["title"] = title
            res["url"] = url
            return res

        if title:
            res = _base_result("appmsg", f"[{fallback_label}] {title}", text=title, msg_type=mt)
            res["title"] = title
            res["url"] = url
            return res
        return _base_result("appmsg", f"[{fallback_label}]", msg_type=mt)

    # 5. 基础媒体 XML（图片 / 表情 / 视频 / 语音）
    if root.find(".//img") is not None or root_tag == "img":
        return _base_result("image", "[图片]", msg_type=mt)
    if root.find(".//emoji") is not None or root_tag == "emoji":
        return _base_result("emoji", "[动画表情]", msg_type=mt)
    if root.find(".//videomsg") is not None or root_tag == "videomsg":
        return _base_result("video", "[视频]", msg_type=mt)
    if root.find(".//voicemsg") is not None or root_tag == "voicemsg":
        return _base_result("voice", "[语音]", msg_type=mt)

    return _base_result("xml_fallback", f"[{fallback_label}]", msg_type=mt)


def clean_wx_content(content: str, msg_type: str = "") -> str:
    """将微信原始消息正文清洗为可读文本摘要（供 Prompt、分析与界面展示共用）。"""
    return str(parse_rich_message(content, msg_type=msg_type)["summary"])
