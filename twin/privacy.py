"""出站隐私脱敏闸门（问题 #21 核心模块）。

在将聊天上下文或提示词发往第三方云端 LLM / MCP 宿主前，按规则将敏感信息替换为
占位符（如 ``[[PII_PHONE_1]]``），并仅在**内存中**保留一次性可逆 ``vault`` 映射，
绝不向磁盘持久化任何明文敏感映射表。

所有数字边界均使用 CJK 安全的 ``(?<![0-9])...(?![0-9])`` + ``re.ASCII``（并内置 1:1 全角数字
``０-９`` / ``＋`` / ``－`` 归一化检测视图，确保既支持全角敏感信息无损脱敏还原，
又绝不误命中阿拉伯-印地数字 ``٦٢٢...``）。
"""
from __future__ import annotations

import datetime as dt
import math
import re
from collections.abc import Callable, Mapping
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

# 1:1 全角数字/符号归一化表（len 严格不变，匹配索引可直接映射回原文切片）
_FULLWIDTH_TRANS = str.maketrans(
    {
        **{0xFF10 + i: ord("0") + i for i in range(10)},
        0xFF0B: ord("+"),
        0xFF0D: ord("-"),
        0xFF38: ord("X"),
        0xFF58: ord("x"),
        0x3000: ord(" "),
        0x00A0: ord(" "),
    }
)

# 预扫描输入中已存在的 [[PII_...]] 字面量，分配新占位符时跳过冲突避免跨字段泄密
_MARKER_RE = re.compile(r"\[\[PII_[A-Z0-9_]+\]\]", re.ASCII)

# API Key / Token（CJK 与标识符安全边界，统一 ASCII）
_SECRET_RE = re.compile(
    r"(?<![A-Za-z0-9_-])("
    r"sk-[A-Za-z0-9_-]{16,}"
    r"|ms-[A-Za-z0-9_-]{16,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|glpat-[A-Za-z0-9_-]{20,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{35}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"
    r")(?![A-Za-z0-9_-])",
    re.ASCII,
)

# Bearer 凭证（保留 "Bearer " 前缀，仅脱敏凭证值）
_BEARER_RE = re.compile(
    r"(?<![A-Za-z0-9_-])((?i:Bearer)\s+)([A-Za-z0-9._~+/-]{16,}=*)(?![A-Za-z0-9._~+/-=])",
    re.ASCII,
)

# 邮箱（默认关闭；允许句尾英文句号，如 "my email is a@b.com."）
_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9_%+-]|\.[A-Za-z0-9])",
    re.ASCII,
)
_EMAIL_TAIL_RE = re.compile(r"^@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9_%+-]|\.[A-Za-z0-9])", re.ASCII)

# 18 位与 15 位中国大陆居民身份证
_ID18_RE = re.compile(
    r"(?<![0-9])[1-9][0-9]{5}(?:18|19|20)[0-9]{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01])[0-9]{3}[0-9Xx](?![0-9])",
    re.ASCII,
)
_ID15_RE = re.compile(
    r"(?<![0-9])[1-9][0-9]{5}[0-9]{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01])[0-9]{3}(?![0-9])",
    re.ASCII,
)

# 银行卡候选（连续 13–19 位，及 6-4-4-5 / 6-4-4-4-1 / 4-6-5 / 6-4-4-3 / 6-13 / 4-4-4-4-3 等分组格式）
# 分组串额外在 _sub_card 中做前后同分隔符数字边界检查，严禁对 20/21+ 位分组串做局部截断脱敏
_BANK_CARD_RE = re.compile(
    r"(?<![0-9])(?:"
    r"[0-9]{13,19}"
    r"|[0-9]{6}(?:[ -][0-9]{4}){2,3}(?:[ -][0-9]{1,5})?"
    r"|[0-9]{4}[ -][0-9]{6}[ -][0-9]{5}"
    r"|[0-9]{6}[ -][0-9]{13}"
    r"|[0-9]{4}(?:[ -][0-9]{4}){2,3}(?:[ -][0-9]{1,5})?"
    r")(?![0-9])",
    re.ASCII,
)

# 中国大陆手机号（支持 3-4-4、4-3-4 分组与可选 +86 前缀；紧邻汉字安全）
_PHONE_RE = re.compile(
    r"(?<![0-9])(?:\+?86[\s-]?)?(?:"
    r"1[3-9][0-9]{9}"
    r"|1[3-9][0-9][ \u00a0-][0-9]{4}[ \u00a0-][0-9]{4}"
    r"|1[3-9][0-9]{2}[ \u00a0-][0-9]{3}[ \u00a0-][0-9]{4}"
    r")(?![0-9])",
    re.ASCII,
)

# 国内座机（区号 0xx/0xxx-7~8 位号码）
_LANDLINE_RE = re.compile(r"(?<![0-9])0[0-9]{2,3}-[0-9]{7,8}(?![0-9])", re.ASCII)


def _to_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, float) and math.isnan(val):
        return default
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off", ""):
            return False
    return default


_UNTRUSTED_TAG_RE = re.compile(r"</?untrusted_data\b[^>]*>", re.IGNORECASE)


def to_bool(val: Any, default: bool = False) -> bool:
    """严格布尔解析：避免 Python bool('false') / bool('0') 返回 True。"""
    return _to_bool(val, default)


def sanitize_prompt_line(text: Any, max_len: int = 160) -> str:
    """压缩换行并中和 untrusted_data 伪造标签，防止持久化提示词注入。"""
    s = re.sub(r"[\r\n]+", " ", str(text or "")).strip()
    s = _UNTRUSTED_TAG_RE.sub(lambda m: m.group(0).replace("<", "＜").replace(">", "＞"), s)
    return s[:max_len]


def wrap_untrusted(text: Any) -> str:
    """安全包裹不可信数据块：转义内部 </untrusted_data> 标签防止定界符逃逸。"""
    safe = _UNTRUSTED_TAG_RE.sub(lambda m: m.group(0).replace("<", "＜").replace(">", "＞"), str(text or ""))
    return f"<untrusted_data>\n{safe}\n</untrusted_data>"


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
    """校验 18 位身份证号：出生日期合法且满足 GB 11643-1999 校验位（仅限 ASCII 数字）。"""
    if len(raw) != 18 or not raw[:17].isascii() or not raw[:17].isdigit():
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
    """校验 15 位老一代身份证号：ASCII 数字结构与出生日期合法。"""
    if len(raw) != 15 or not raw.isascii() or not raw.isdigit():
        return False
    year = 1900 + int(raw[6:8])
    month = int(raw[8:10])
    day = int(raw[10:12])
    return _is_valid_calendar_date(year, month, day)


def _is_valid_luhn(digits: str) -> bool:
    """校验 13–19 位 ASCII 银行卡号是否通过 Luhn 算法（并排除全同数字占位串）。"""
    if not (13 <= len(digits) <= 19) or not digits.isascii() or not digits.isdigit():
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


def _replace_with_norm(
    text: str,
    pattern: re.Pattern[str],
    handler: Callable[[re.Match[str], str, str], str],
) -> str:
    """在 1:1 全角归一化视图上执行正则匹配，并按原索引回取原文切片进行替换。"""
    norm = text.translate(_FULLWIDTH_TRANS)
    parts: list[str] = []
    pos = 0
    for m in pattern.finditer(norm):
        start, end = m.start(), m.end()
        parts.append(text[pos:start])
        orig_slice = text[start:end]
        parts.append(handler(m, orig_slice, norm))
        pos = end
    if pos == 0:
        return text
    parts.append(text[pos:])
    return "".join(parts)


class _PendingTupleRef:
    """内部哨兵：标记尚未完成拓扑构建的目标 tuple 键，避免内层提前固化为 None。"""

    __slots__ = ("key",)

    def __init__(self, key: tuple[int, bool]) -> None:
        self.key = key


def _iter_transform(
    root: Any,
    transform_str: Callable[[str], str] | None,
    *,
    skip_keys: set[str] | frozenset[str] = frozenset(),
) -> Any:
    """使用显式栈与 memo 实现无递归、抗循环引用的深拷贝/脱敏/还原遍历。

    - 支持任意 ``Mapping``（含 ``dict`` 与 ``MappingProxyType``，输出统一为可变 ``dict``）。
    - 对 ``tuple`` 采用 ``_PendingTupleRef`` + 拓扑收敛构建（Kahn 队列），彻底消除
      循环嵌套 ``tuple`` 因提前 finalize 导致的静默 ``None`` 损坏。
    - ``skip_keys`` 按键名**区分大小写**精确匹配；命中键的子树跳过 ``transform_str`` 但仍安全克隆。
    """
    memo: dict[tuple[int, bool], Any] = {}
    tuple_slots: dict[tuple[int, bool], list[Any]] = {}
    tuple_pending_deps: dict[tuple[int, bool], int] = {}
    # target 登记格式：(target_container, target_key, owner_tuple_key_or_None)
    tuple_targets: dict[tuple[int, bool], list[tuple[Any, Any, tuple[int, bool] | None]]] = {}
    holder: list[Any] = [None]
    # 栈指令：("visit", target, target_key, node, skipped, owner_tuple_key)
    stack: list[tuple[Any, Any, Any, Any, bool, tuple[int, bool] | None]] = [
        ("visit", holder, 0, root, False, None)
    ]

    while stack:
        _, target, target_key, node, skipped, owner_key = stack.pop()
        if isinstance(node, str):
            target[target_key] = node if (skipped or transform_str is None) else transform_str(node)
            continue

        if isinstance(node, Mapping):
            key = (id(node), skipped)
            if key in memo:
                target[target_key] = memo[key]
                continue
            out_d: dict[Any, Any] = {}
            memo[key] = out_d
            target[target_key] = out_d
            for k, v in reversed(list(node.items())):
                child_skipped = skipped or (isinstance(k, str) and k in skip_keys)
                stack.append(("visit", out_d, k, v, child_skipped, None))
            continue

        if isinstance(node, list):
            key = (id(node), skipped)
            if key in memo:
                target[target_key] = memo[key]
                continue
            out_l: list[Any] = [None] * len(node)
            memo[key] = out_l
            target[target_key] = out_l
            for idx in range(len(node) - 1, -1, -1):
                stack.append(("visit", out_l, idx, node[idx], skipped, None))
            continue

        if isinstance(node, tuple):
            key = (id(node), skipped)
            if key in tuple_slots:
                target[target_key] = _PendingTupleRef(key)
                tuple_targets[key].append((target, target_key, owner_key))
                if owner_key is not None:
                    tuple_pending_deps[owner_key] += 1
                continue
            slots: list[Any] = [None] * len(node)
            tuple_slots[key] = slots
            tuple_pending_deps[key] = 0
            tuple_targets[key] = [(target, target_key, owner_key)]
            target[target_key] = _PendingTupleRef(key)
            if owner_key is not None:
                tuple_pending_deps[owner_key] += 1
            for idx in range(len(node) - 1, -1, -1):
                stack.append(("visit", slots, idx, node[idx], skipped, key))
            continue

        target[target_key] = node

    # 拓扑收敛构建全部 tuple（Python 不存在纯 tuple 环，所有环必经 list/dict 切断，因此必终止）
    ready = [k for k, deps in tuple_pending_deps.items() if deps == 0]
    while ready:
        cur_key = ready.pop()
        built = tuple(tuple_slots.pop(cur_key))
        memo[cur_key] = built
        for tgt, tgt_key, parent_tuple_key in tuple_targets.pop(cur_key, ()):
            tgt[tgt_key] = built
            if parent_tuple_key is not None:
                tuple_pending_deps[parent_tuple_key] -= 1
                if tuple_pending_deps[parent_tuple_key] == 0:
                    ready.append(parent_tuple_key)

    if tuple_slots:
        raise RuntimeError("检测到无法拓扑解析的纯 tuple 循环引用")

    return holder[0]


def _collect_reserved_markers(root: Any) -> set[str]:
    """显式栈预扫描全部待脱敏字符串，收集已存在的 ``[[PII_...]]`` 占位符以防碰撞。"""
    markers: set[str] = set()
    seen: set[int] = set()
    stack: list[Any] = [root]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            if "[[PII_" in node:
                markers.update(_MARKER_RE.findall(node))
            continue
        if isinstance(node, (Mapping, list, tuple)):
            nid = id(node)
            if nid in seen:
                continue
            seen.add(nid)
            if isinstance(node, Mapping):
                stack.extend(node.values())
            else:
                stack.extend(node)
    return markers


def _clone_obj(obj: Any) -> Any:
    return _iter_transform(obj, None)


def _has_space_card_prefix(before: str) -> bool:
    """判断归一化前置文本是否以疑似超长分组卡号开头（非 :/./- 附着的 >=4 位 ASCII 数字 + 空格）。"""
    if len(before) < 5 or before[-1] != " ":
        return False
    i = len(before) - 2
    digit_count = 0
    while i >= 0 and before[i].isascii() and before[i].isdigit():
        digit_count += 1
        i -= 1
    if digit_count < 4:
        return False
    return i < 0 or before[i] not in ":.-"


class _RedactionContext:
    """单次脱敏调用的内存上下文（相同明文复用同一占位符，自动避开预埋标记）。"""

    def __init__(self, config: dict[str, bool], reserved_markers: set[str] | None = None) -> None:
        self.config = config
        self.vault: dict[str, str] = {}
        self._reverse: dict[str, str] = {}
        self._counters: dict[str, int] = {}
        self._reserved: set[str] = set(reserved_markers or ())
        self.hit_count = 0

    def register(self, kind: str, raw: str) -> str:
        self.hit_count += 1
        existing = self._reverse.get(raw)
        if existing is not None:
            return existing
        seq = self._counters.get(kind, 0) + 1
        token = f"[[PII_{kind}_{seq}]]"
        while token in self._reserved or token in self.vault:
            seq += 1
            token = f"[[PII_{kind}_{seq}]]"
        self._counters[kind] = seq
        self._reserved.add(token)
        self._reverse[raw] = token
        self.vault[token] = raw
        return token

    def apply_text(self, text: str) -> str:
        if not text or not self.config["enabled"]:
            return text
        out = text

        # 顺序很关键：密钥/Bearer -> 邮箱 -> 18位身份证 -> 15位身份证 -> 银行卡 -> 手机号 -> 座机
        if self.config["mask_secret"]:
            out = _SECRET_RE.sub(lambda m: self.register("SECRET", m.group(0)), out)
            out = _BEARER_RE.sub(lambda m: m.group(1) + self.register("SECRET", m.group(2)), out)

        if self.config["mask_email"]:
            out = _EMAIL_RE.sub(lambda m: self.register("EMAIL", m.group(0)), out)

        if self.config["mask_id_card"]:
            def _sub_id18(m: re.Match[str], orig: str, _norm: str) -> str:
                return self.register("ID", orig) if _is_valid_id18(m.group(0)) else orig

            def _sub_id15(m: re.Match[str], orig: str, _norm: str) -> str:
                return self.register("ID", orig) if _is_valid_id15(m.group(0)) else orig

            out = _replace_with_norm(out, _ID18_RE, _sub_id18)
            out = _replace_with_norm(out, _ID15_RE, _sub_id15)

        if self.config["mask_bank_card"]:
            def _sub_card(m: re.Match[str], orig: str, norm_text: str) -> str:
                cand = m.group(0)
                before = norm_text[: m.start()]
                after = norm_text[m.end() :]
                has_hyphen = "-" in cand
                has_space = " " in cand
                # 严禁对超长同分隔符数字分组串（如 20/21/22 位）做局部截断脱敏
                if has_hyphen and (
                    (len(before) >= 2 and before[-1] == "-" and before[-2].isascii() and before[-2].isdigit())
                    or (len(after) >= 2 and after[0] == "-" and after[1].isascii() and after[1].isdigit())
                ):
                    return orig
                if has_space and (
                    _has_space_card_prefix(before)
                    or (len(after) >= 2 and after[0] == " " and after[1].isascii() and after[1].isdigit())
                ):
                    return orig

                digits = cand.replace(" ", "").replace("-", "")

                def _is_cn_prefixed_phone(num: str) -> bool:
                    return (len(num) == 13 and num.startswith("861") and num[3] in "3456789") or (
                        len(num) == 15 and num.startswith("00861") and num[5] in "3456789"
                    )

                # 若 :/./- 附着的 4 位数字（如 2026-12-2026 / 1.2345 / 12:3456）被吞入 >19 位纯空格分组匹配，
                # 剥离首段 4 位前缀后仍校验尾部边界与 Luhn，防止真实 16 位卡号漏脱敏
                if (
                    has_space
                    and not has_hyphen
                    and len(digits) > 19
                    and before
                    and before[-1] in ":.-"
                    and len(cand) > 5
                    and cand[4] == " "
                    and not (len(after) >= 2 and after[0] == " " and after[1].isascii() and after[1].isdigit())
                ):
                    rest_digits = cand[5:].replace(" ", "")
                    if not _is_cn_prefixed_phone(rest_digits) and _is_valid_luhn(rest_digits):
                        return orig[:5] + self.register("CARD", orig[5:])

                # 跳过带国码的 13 位 861... 与 15 位 00861... 大陆手机号，使其独立受 mask_phone 开关控制
                if _is_cn_prefixed_phone(digits):
                    return orig
                return self.register("CARD", orig) if _is_valid_luhn(digits) else orig

            out = _replace_with_norm(out, _BANK_CARD_RE, _sub_card)

        if self.config["mask_phone"]:
            def _sub_phone(_m: re.Match[str], orig: str, norm_text: str) -> str:
                # 当 mask_email=False 时避免把 13800138000@qq.com 拆成 [[PII_PHONE_1]]@qq.com
                if _EMAIL_TAIL_RE.match(norm_text[_m.end() :]):
                    return orig
                return self.register("PHONE", orig)

            out = _replace_with_norm(out, _PHONE_RE, _sub_phone)
            out = _replace_with_norm(out, _LANDLINE_RE, lambda _m, orig, _n: self.register("TEL", orig))

        return out

    def apply_obj(self, obj: Any) -> Any:
        return _iter_transform(obj, self.apply_text)


def _compile_restore_pattern(vault: Mapping[str, str]) -> re.Pattern[str] | None:
    keys = sorted((k for k in vault if k), key=len, reverse=True)
    if not keys:
        return None
    return re.compile("|".join(re.escape(k) for k in keys))


def redact_text(text: str, config: dict[str, bool] | None = None) -> tuple[str, dict[str, str], int]:
    """对单段文本执行出站隐私脱敏，返回 ``(脱敏文本, 内存 vault, 命中次数)``。"""
    cfg = normalize_privacy_config(config)
    if not text or not cfg["enabled"]:
        return text, {}, 0
    ctx = _RedactionContext(cfg, reserved_markers=_collect_reserved_markers(text))
    redacted = ctx.apply_text(text)
    return redacted, ctx.vault, ctx.hit_count


def redact_payload(obj: Any, config: dict[str, bool] | None = None) -> tuple[Any, dict[str, str], int]:
    """递归（迭代栈实现）脱敏嵌套载荷（仅替换字符串值，不修改输入对象与 dict 键名）。

    返回 ``(脱敏副本, 内存 vault, 脱敏命中次数)``；支持深层嵌套与循环引用。
    """
    cfg = normalize_privacy_config(config)
    if not cfg["enabled"]:
        return _clone_obj(obj), {}, 0
    ctx = _RedactionContext(cfg, reserved_markers=_collect_reserved_markers(obj))
    redacted = ctx.apply_obj(obj)
    return redacted, ctx.vault, ctx.hit_count


def restore_text(text: str, vault: Mapping[str, str]) -> str:
    """使用单次正则扫描还原文本中的占位符（自动忽略空键，防止链式二次替换）。"""
    if not text or not vault:
        return text
    pattern = _compile_restore_pattern(vault)
    if pattern is None:
        return text
    return pattern.sub(lambda m: vault[m.group(0)], text)


def restore_payload(
    obj: Any,
    vault: Mapping[str, str],
    *,
    skip_keys: set[str] | frozenset[str] | None = None,
) -> Any:
    """使用迭代栈还原嵌套载荷中的占位符（支持循环引用与深层嵌套，自动过滤空 vault 键）。

    ``skip_keys`` 命中的键子树保持脱敏占位符原样（键名**区分大小写**）。
    """
    if not vault:
        return _clone_obj(obj)
    pattern = _compile_restore_pattern(vault)
    if pattern is None:
        return _clone_obj(obj)
    skipped = skip_keys or frozenset()
    return _iter_transform(obj, lambda s: pattern.sub(lambda m: vault[m.group(0)], s), skip_keys=skipped)
