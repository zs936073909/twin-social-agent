"""出站隐私脱敏闸门（问题 #21 核心模块）。

在将聊天上下文或提示词发往第三方云端 LLM / MCP 宿主前，按规则将敏感信息替换为
占位符（如 ``[[PII_PHONE_1]]``），并仅在**内存中**保留一次性可逆 ``vault`` 映射，
绝不向磁盘持久化任何明文敏感映射表。

所有数字边界均使用 CJK 安全的 ``(?<!\\d)...(?!\\d)`` 而非 ``\\b``，避免紧邻汉字时漏脱敏。
"""
from __future__ import annotations

import datetime as dt
import re
from collections.abc import Mapping
from typing import Any

# 与 PROJECT.md § 5.2 对齐的默认脱敏配置（mask_email 默认关以免影响业务沟通）
DEFAULT_PRIVACY_CONFIG: dict[str, bool] = {
    "enabled": True,
    "mask_phone": True,
    "mask_id_card": True,
    "mask_bank_card": True,
    "mask_email": False,
    "mask_secret": True,
    "keep_local_display": True,
    "restore_in_replies": False,
}

PRIVACY_SYSTEM_NOTICE = (
    "【隐私占位符说明】输入中形如 [[PII_PHONE_1]]、[[PII_ID_1]]、[[PII_CARD_1]]、"
    "[[PII_EMAIL_1]]、[[PII_SECRET_1]]、[[PII_TEL_1]] 的标记是本地已脱敏的敏感信息占位符。"
    "严禁猜测、改写、拆分或删除它们；如需在输出中指代，请原样保留占位符。"
)

# GB 11643-1999 十八位身份证加权系数与校验码映射
_ID18_WEIGHTS: tuple[int, ...] = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_ID18_CHECK_MAP = "10X98765432"

# API Key / Token（CJK 与标识符安全边界）
_SECRET_RE = re.compile(
    r"(?<![A-Za-z0-9_-])("
    r"sk-[A-Za-z0-9_-]{16,}"
    r"|ms-[A-Za-z0-9_-]{16,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|glpat-[A-Za-z0-9_-]{20,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{35}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"
    r")(?![A-Za-z0-9_-])"
)

# 邮箱（默认关闭）
_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9._%+-])"
)

# 18 位与 15 位中国大陆居民身份证
_ID18_RE = re.compile(
    r"(?<!\d)[1-9]\d{5}(?:18|19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)
_ID15_RE = re.compile(
    r"(?<!\d)[1-9]\d{5}\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}(?!\d)"
)

# 银行卡候选（13–19 位纯数字，或常见 4 位分组 / 6+4+... 空格/横线格式），命中后再做 Luhn 校验
_BANK_CARD_RE = re.compile(
    r"(?<!\d)(?:"
    r"\d{13,19}"
    r"|\d{4}(?:[ -]\d{4}){2,3}(?:[ -]\d{1,4})?"
    r"|\d{6}(?:[ -]\d{4}){2,3}"
    r")(?!\d)"
)

# 中国大陆手机号（紧邻汉字安全，支持带空格/横线及可选 +86 前缀）
_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?86[\s-]?)?(?:1[3-9]\d{9}|1[3-9]\d[\s-]\d{4}[\s-]\d{4})(?!\d)"
)

# 国内座机（区号 0xx/0xxx-7~8 位号码）
_LANDLINE_RE = re.compile(r"(?<!\d)0\d{2,3}-\d{7,8}(?!\d)")


def _to_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off", ""):
            return False
    return default


def normalize_privacy_config(config: Mapping[str, Any] | None = None) -> dict[str, bool]:
    """合并并布尔规范化脱敏配置，缺省键回退到 DEFAULT_PRIVACY_CONFIG。"""
    out = dict(DEFAULT_PRIVACY_CONFIG)
    if not config:
        return out
    for key, default_val in DEFAULT_PRIVACY_CONFIG.items():
        if key in config:
            out[key] = _to_bool(config[key], default_val)
    return out


def _is_valid_calendar_date(year: int, month: int, day: int) -> bool:
    try:
        dt.date(year, month, day)
    except ValueError:
        return False
    return True


def _is_valid_id18(raw: str) -> bool:
    """校验 18 位身份证号：出生日期合法且满足 GB 11643-1999 校验位。"""
    if len(raw) != 18 or not raw[:17].isdigit():
        return False
    year = int(raw[6:10])
    month = int(raw[10:12])
    day = int(raw[12:14])
    if not _is_valid_calendar_date(year, month, day):
        return False
    total = sum(int(raw[i]) * _ID18_WEIGHTS[i] for i in range(17))
    expected = _ID18_CHECK_MAP[total % 11]
    return raw[17].upper() == expected


def _is_valid_id15(raw: str) -> bool:
    """校验 15 位老一代身份证号：数字结构与出生日期合法。"""
    if len(raw) != 15 or not raw.isdigit():
        return False
    year = 1900 + int(raw[6:8])
    month = int(raw[8:10])
    day = int(raw[10:12])
    return _is_valid_calendar_date(year, month, day)


def _is_valid_luhn(digits: str) -> bool:
    """校验 13–19 位银行卡号是否通过 Luhn 算法（并排除全同数字占位串）。"""
    if not (13 <= len(digits) <= 19) or not digits.isdigit():
        return False
    if len(set(digits)) <= 1:
        return False
    checksum = 0
    parity = len(digits) % 2
    for idx, ch in enumerate(digits):
        n = int(ch)
        if idx % 2 == parity:
            n *= 2
            if n > 9:
                n -= 9
        checksum += n
    return checksum % 10 == 0


class _RedactionContext:
    """单次脱敏调用的内存上下文（相同明文复用同一占位符）。"""

    def __init__(self, config: dict[str, bool]) -> None:
        self.config = config
        self.vault: dict[str, str] = {}
        self._reverse: dict[str, str] = {}
        self._counters: dict[str, int] = {}
        self.hit_count = 0

    def register(self, kind: str, raw: str) -> str:
        self.hit_count += 1
        existing = self._reverse.get(raw)
        if existing is not None:
            return existing
        seq = self._counters.get(kind, 0) + 1
        self._counters[kind] = seq
        token = f"[[PII_{kind}_{seq}]]"
        self._reverse[raw] = token
        self.vault[token] = raw
        return token

    def apply_text(self, text: str) -> str:
        if not text or not self.config["enabled"]:
            return text
        out = text

        # 顺序很关键：密钥 -> 邮箱 -> 18位身份证 -> 15位身份证 -> 银行卡 -> 手机号 -> 座机
        if self.config["mask_secret"]:
            out = _SECRET_RE.sub(lambda m: self.register("SECRET", m.group(0)), out)

        if self.config["mask_email"]:
            out = _EMAIL_RE.sub(lambda m: self.register("EMAIL", m.group(0)), out)

        if self.config["mask_id_card"]:
            def _sub_id18(m: re.Match[str]) -> str:
                raw = m.group(0)
                return self.register("ID", raw) if _is_valid_id18(raw) else raw

            def _sub_id15(m: re.Match[str]) -> str:
                raw = m.group(0)
                return self.register("ID", raw) if _is_valid_id15(raw) else raw

            out = _ID18_RE.sub(_sub_id18, out)
            out = _ID15_RE.sub(_sub_id15, out)

        if self.config["mask_bank_card"]:
            def _sub_card(m: re.Match[str]) -> str:
                raw = m.group(0)
                digits = re.sub(r"[\s-]", "", raw)
                return self.register("CARD", raw) if _is_valid_luhn(digits) else raw

            out = _BANK_CARD_RE.sub(_sub_card, out)

        if self.config["mask_phone"]:
            out = _PHONE_RE.sub(lambda m: self.register("PHONE", m.group(0)), out)
            out = _LANDLINE_RE.sub(lambda m: self.register("TEL", m.group(0)), out)

        return out

    def apply_obj(self, obj: Any) -> Any:
        if isinstance(obj, str):
            return self.apply_text(obj)
        if isinstance(obj, dict):
            return {k: self.apply_obj(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.apply_obj(item) for item in obj]
        if isinstance(obj, tuple):
            return tuple(self.apply_obj(item) for item in obj)
        return obj


def _clone_obj(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _clone_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_clone_obj(item) for item in obj]
    if isinstance(obj, tuple):
        return tuple(_clone_obj(item) for item in obj)
    return obj


def redact_text(text: str, config: dict[str, bool] | None = None) -> tuple[str, dict[str, str], int]:
    """对单段文本执行出站隐私脱敏，返回 ``(脱敏文本, 内存 vault, 命中次数)``。"""
    cfg = normalize_privacy_config(config)
    if not text or not cfg["enabled"]:
        return text, {}, 0
    ctx = _RedactionContext(cfg)
    redacted = ctx.apply_text(text)
    return redacted, ctx.vault, ctx.hit_count


def redact_payload(obj: Any, config: dict[str, bool] | None = None) -> tuple[Any, dict[str, str], int]:
    """递归脱敏嵌套载荷（仅替换字符串值，不修改输入对象与 dict 键名）。

    返回 ``(脱敏副本, 内存 vault, 脱敏命中次数)``。
    """
    cfg = normalize_privacy_config(config)
    if not cfg["enabled"]:
        return _clone_obj(obj), {}, 0
    ctx = _RedactionContext(cfg)
    redacted = ctx.apply_obj(obj)
    return redacted, ctx.vault, ctx.hit_count


def restore_text(text: str, vault: Mapping[str, str]) -> str:
    """使用单次正则扫描还原文本中的占位符（防止链式二次替换）。"""
    if not text or not vault:
        return text
    pattern = re.compile("|".join(re.escape(k) for k in sorted(vault, key=len, reverse=True)))
    return pattern.sub(lambda m: vault[m.group(0)], text)


def restore_payload(
    obj: Any,
    vault: Mapping[str, str],
    *,
    skip_keys: set[str] | frozenset[str] | None = None,
) -> Any:
    """递归还原嵌套载荷中的占位符；``skip_keys`` 命中的键子树保持脱敏占位符原样。"""
    skipped = skip_keys or frozenset()
    if not vault:
        return _clone_obj(obj)
    pattern = re.compile("|".join(re.escape(k) for k in sorted(vault, key=len, reverse=True)))

    def _walk(node: Any) -> Any:
        if isinstance(node, str):
            return pattern.sub(lambda m: vault[m.group(0)], node)
        if isinstance(node, dict):
            res: dict[Any, Any] = {}
            for k, v in node.items():
                if isinstance(k, str) and k in skipped:
                    res[k] = _clone_obj(v)
                else:
                    res[k] = _walk(v)
            return res
        if isinstance(node, list):
            return [_walk(item) for item in node]
        if isinstance(node, tuple):
            return tuple(_walk(item) for item in node)
        return node

    return _walk(obj)
