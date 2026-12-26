"""微信收发传输层：封装 fork 后的 wechatauto_fork，补齐托盘唤醒、键鼠避让、剪贴板保护与发送回读校验。"""
from __future__ import annotations

import ctypes
import logging
import os
import sqlite3
import struct
import subprocess
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any

log = logging.getLogger("twin.transport")

WEIXIN_DEFAULT_EXES = [
    r"C:\Program Files\Tencent\Weixin\Weixin.exe",
    r"D:\Program Files\Tencent\Weixin\Weixin.exe",
    r"C:\Program Files (x86)\Tencent\WeChat\WeChat.exe",
]

# 剪贴板快照最大总内存（16MB）与 OpenClipboard 最大重试次数
MAX_CLIPBOARD_SNAPSHOT_BYTES = 16 * 1024 * 1024
CLIPBOARD_OPEN_RETRIES = 3
CLIPBOARD_RETRY_DELAY_S = 0.05

# Win32 标准剪贴板格式常量（跨平台可用，避免强依赖 win32con）
CF_TEXT = 1
CF_BITMAP = 2
CF_METAFILEPICT = 3
CF_OEMTEXT = 7
CF_DIB = 8
CF_PALETTE = 9
CF_UNICODETEXT = 13
CF_ENHMETAFILE = 14
CF_HDROP = 15
CF_LOCALE = 16
CF_DIBV5 = 17
_SAFE_STANDARD_FORMATS: frozenset[int] = frozenset(
    {CF_TEXT, CF_DIB, CF_UNICODETEXT, CF_HDROP, CF_DIBV5}
)
# Windows 系统自动合成或可安全忽略的伴生格式：跳过备份但不得阻塞正常恢复
_AUTO_SYNTH_FORMATS: frozenset[int] = frozenset(
    {CF_BITMAP, CF_METAFILEPICT, CF_OEMTEXT, CF_PALETTE, CF_ENHMETAFILE, CF_LOCALE}
)
_SAFE_REGISTERED_FORMAT_NAMES: tuple[str, ...] = ("HTML Format", "Rich Text Format")

_DB_ERRORS = (sqlite3.Error, OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError)


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


def _load_pyperclip() -> Any:
    """延迟导入 pyperclip，避免 Linux 无该依赖或剪贴板后端时模块导入崩溃。"""
    try:
        import pyperclip
    except ImportError:
        log.debug("未安装 pyperclip，跳过纯文本剪贴板回退")
        return None
    return pyperclip


def _load_win32clipboard() -> Any:
    """延迟导入 win32clipboard（仅 Windows 可用）。"""
    if os.name != "nt":
        return None
    try:
        import win32clipboard
    except ImportError:
        log.debug("未安装 win32clipboard，降级使用 pyperclip 纯文本剪贴板备份")
        return None
    return win32clipboard


def _pack_hdrop_bytes(paths: list[str] | tuple[str, ...]) -> bytes:
    """将文件路径序列打包为 Win32 CF_HDROP 所需的 DROPFILES 字节流（UTF-16-LE 双零结尾）。"""
    header = struct.pack("<Illii", 20, 0, 0, 0, 1)
    if not paths:
        return header + b"\0\0"
    body = ("\0".join(paths) + "\0").encode("utf-16-le") + b"\0\0"
    return header + body


def _estimate_clip_size(data: Any) -> int:
    if isinstance(data, (bytes, bytearray, memoryview)):
        return len(data)
    if isinstance(data, str):
        return len(data.encode("utf-16-le")) + 2
    if isinstance(data, (tuple, list)):
        return 20 + sum(len(str(p).encode("utf-16-le")) + 2 for p in data) + 2
    return 0


def _open_clipboard_with_retry(cb: Any, retries: int = CLIPBOARD_OPEN_RETRIES) -> bool:
    for attempt in range(max(1, retries)):
        try:
            cb.OpenClipboard()
            return True
        except Exception as exc:  # noqa: BLE001 - Win32 pywintypes.error 等占用异常需重试
            log.debug("OpenClipboard 第 %d 次失败: %s", attempt + 1, exc)
            if attempt + 1 < retries:
                time.sleep(CLIPBOARD_RETRY_DELAY_S)
    return False


def _close_clipboard_quietly(cb: Any) -> None:
    try:
        cb.CloseClipboard()
    except Exception as exc:  # noqa: BLE001 - 关闭失败不影响上层逻辑
        log.debug("CloseClipboard 失败: %s", exc)


def _get_clip_seq_num(cb: Any) -> int | None:
    getter = getattr(cb, "GetClipboardSequenceNumber", None)
    if not callable(getter):
        return None
    try:
        return int(getter())
    except Exception as exc:  # noqa: BLE001 - 兼容精简 mock/旧驱动
        log.debug("读取 GetClipboardSequenceNumber 失败: %s", exc)
        return None


def _normalize_file_list(paths: list[str] | tuple[str, ...]) -> list[str]:
    return sorted(os.path.normcase(os.path.abspath(str(p))) for p in paths)


def _norm_clip_text(text: str) -> str:
    return text.replace("\r\n", "\n")


class _ClipboardSnapshot:
    """跨平台剪贴板快照：Windows 优先备份常见数据格式，否则降级 pyperclip 纯文本。

    安全策略：
    - 仅备份 ``CF_UNICODETEXT``/``CF_TEXT``/``CF_DIB``/``CF_DIBV5``/``CF_HDROP`` 及
      ``HTML Format``/``Rich Text Format``，忽略 Windows 自动合成的伴生格式
      （如 ``CF_LOCALE``/``CF_OEMTEXT``/``CF_BITMAP``）以免误阻断恢复。
    - 限制快照总内存 <= 16MB，超限跳过对应核心格式并置 ``_truncated_by_size``。
    - 恢复顺序：序号未变直接跳过 ``EmptyClipboard()``；否则必须先通过
      ``_matches_expected_write()``（含序号缺失/异常时也绝不盲清！），确认未被
      用户新内容覆盖且未因超限丢核心数据时才执行恢复。
    """

    def __init__(
        self,
        *,
        max_bytes: int = MAX_CLIPBOARD_SNAPSHOT_BYTES,
        win32clipboard_mod: Any = None,
        pyperclip_mod: Any = None,
    ) -> None:
        self.max_bytes = max_bytes
        self._cb_override = win32clipboard_mod
        self._pp_override = pyperclip_mod
        self._backend = ""
        self._saved = False
        self._seq_num: int | None = None
        self._skipped_any = False
        self._truncated_by_size = False
        self._entries: list[tuple[int, Any]] = []
        self._text_backup: str | None = None

    def _resolve_cb(self) -> Any:
        return self._cb_override if self._cb_override is not None else _load_win32clipboard()

    def _resolve_pp(self) -> Any:
        return self._pp_override if self._pp_override is not None else _load_pyperclip()

    def _allowed_registered_formats(self, cb: Any) -> dict[int, str]:
        out: dict[int, str] = {}
        reg = getattr(cb, "RegisterClipboardFormat", None)
        if not callable(reg):
            return out
        for name in _SAFE_REGISTERED_FORMAT_NAMES:
            try:
                fmt_id = int(reg(name))
                if fmt_id > 0:
                    out[fmt_id] = name
            except Exception as exc:  # noqa: BLE001 - 格式注册失败不影响其余格式
                log.debug("注册剪贴板格式 %s 失败: %s", name, exc)
        return out

    def save(self) -> bool:
        """保存当前剪贴板内容快照；失败时仅记录日志并安全返回 False。"""
        self._backend = ""
        self._saved = False
        self._seq_num = None
        self._skipped_any = False
        self._truncated_by_size = False
        self._entries = []
        self._text_backup = None

        cb = self._resolve_cb()
        if cb is not None:
            if not _open_clipboard_with_retry(cb):
                log.warning("剪贴板打开失败，跳过 win32 多格式备份")
                return False
            try:
                self._seq_num = _get_clip_seq_num(cb)
                reg_map = self._allowed_registered_formats(cb)
                total_bytes = 0
                fmt = cb.EnumClipboardFormats(0)
                while fmt:
                    is_std = fmt in _SAFE_STANDARD_FORMATS
                    is_reg = fmt in reg_map
                    if not (is_std or is_reg):
                        if fmt in _AUTO_SYNTH_FORMATS:
                            log.debug("跳过 Windows 系统合成/伴生剪贴板格式: %s", fmt)
                        else:
                            self._skipped_any = True
                            log.debug("跳过非白名单/易失效剪贴板格式: %s", fmt)
                        fmt = cb.EnumClipboardFormats(fmt)
                        continue
                    try:
                        raw = cb.GetClipboardData(fmt)
                    except Exception as exc:  # noqa: BLE001 - 延时渲染格式可能抛异常
                        self._skipped_any = True
                        log.debug("读取剪贴板格式 %s 失败，已跳过: %s", fmt, exc)
                        fmt = cb.EnumClipboardFormats(fmt)
                        continue

                    if fmt == CF_HDROP and isinstance(raw, (tuple, list)):
                        payload: Any = _pack_hdrop_bytes(list(raw))
                    elif isinstance(raw, (bytes, bytearray, memoryview, str)):
                        payload = bytes(raw) if isinstance(raw, (bytearray, memoryview)) else raw
                    else:
                        self._skipped_any = True
                        log.debug("跳过非数据型剪贴板格式 %s (type=%s)", fmt, type(raw).__name__)
                        fmt = cb.EnumClipboardFormats(fmt)
                        continue

                    size = _estimate_clip_size(payload)
                    if total_bytes + size > self.max_bytes:
                        self._truncated_by_size = True
                        log.warning(
                            "剪贴板快照超过上限 (%d B)，跳过格式 %s（当前格式大小 %d B）",
                            self.max_bytes,
                            reg_map.get(fmt, fmt),
                            size,
                        )
                        fmt = cb.EnumClipboardFormats(fmt)
                        continue

                    total_bytes += size
                    self._entries.append((fmt, payload))
                    fmt = cb.EnumClipboardFormats(fmt)

                self._backend = "win32"
                self._saved = True
                return True
            except Exception as exc:  # noqa: BLE001 - 备份失败不得阻断发送
                log.warning("保存 win32 剪贴板快照异常: %s", exc)
                self._entries = []
                return False
            finally:
                _close_clipboard_quietly(cb)

        pp = self._resolve_pp()
        if pp is None:
            return False
        try:
            self._text_backup = pp.paste()
            self._backend = "pyperclip"
            self._saved = True
            return True
        except Exception as exc:  # noqa: BLE001 - 无剪贴板环境降级
            log.debug("pyperclip 备份纯文本剪贴板失败: %s", exc)
            return False

    @staticmethod
    def _collect_expected_texts(
        expected_written_text: str | None,
        expected_written_texts: tuple[str, ...] | list[str],
    ) -> list[str]:
        out: list[str] = []
        if expected_written_text:
            out.append(expected_written_text)
        for item in expected_written_texts:
            if item and item not in out:
                out.append(item)
        return out

    def _matches_expected_write(
        self,
        cb: Any,
        expected_texts: list[str],
        expected_written_files: list[str] | None,
    ) -> bool:
        """检查当前剪贴板是否仍等于本次发送刚写入的内容（未发生用户新复制）。"""
        if expected_texts:
            norm_expected = {_norm_clip_text(t) for t in expected_texts}
            try:
                cur_text = cb.GetClipboardData(CF_UNICODETEXT)
                if isinstance(cur_text, str) and _norm_clip_text(cur_text) in norm_expected:
                    return True
            except Exception as exc:  # noqa: BLE001 - 格式已变更则继续尝试文件校验
                log.debug("校验预期写入文本失败: %s", exc)
        if expected_written_files:
            try:
                cur_files = cb.GetClipboardData(CF_HDROP)
                if isinstance(cur_files, (tuple, list)):
                    return _normalize_file_list(list(cur_files)) == _normalize_file_list(expected_written_files)
            except Exception as exc:  # noqa: BLE001 - 格式已变更则视为被用户覆盖
                log.debug("校验预期写入文件失败: %s", exc)
        return False

    def restore(
        self,
        *,
        expected_written_text: str | None = None,
        expected_written_texts: tuple[str, ...] | list[str] = (),
        expected_written_files: list[str] | None = None,
    ) -> bool:
        """恢复剪贴板快照；吞掉恢复异常并记录日志，避免覆盖上层发送结果。"""
        if not self._saved:
            return False

        expected_texts = self._collect_expected_texts(expected_written_text, expected_written_texts)

        if self._backend == "win32":
            cb = self._resolve_cb()
            if cb is None:
                return False
            if not _open_clipboard_with_retry(cb):
                log.warning("恢复剪贴板时 OpenClipboard 失败，已放弃恢复")
                return False
            try:
                cur_seq = _get_clip_seq_num(cb)
                if self._seq_num is not None and cur_seq is not None and cur_seq == self._seq_num:
                    log.debug("剪贴板序号未变化（%s），跳过 EmptyClipboard 恢复", cur_seq)
                    return False
                if not self._matches_expected_write(cb, expected_texts, expected_written_files):
                    log.info(
                        "剪贴板内容不匹配本次发送内容（seq %s -> %s），放弃恢复以免覆写用户新复制内容",
                        self._seq_num,
                        cur_seq,
                    )
                    return False
                if self._truncated_by_size:
                    log.warning("剪贴板快照存在超限未备份的核心格式，已放弃清空与部分恢复以免丢失用户数据")
                    return False
                if (self._seq_num is None or cur_seq is None) and self._skipped_any:
                    log.warning("剪贴板序号不可用且存在未备份的非合成格式，已放弃清空与部分恢复以免丢失用户数据")
                    return False
                cb.EmptyClipboard()
                for fmt, payload in self._entries:
                    try:
                        cb.SetClipboardData(fmt, payload)
                    except Exception as exc:  # noqa: BLE001 - 单格式恢复失败继续恢复其余格式
                        log.warning("恢复剪贴板格式 %s 失败: %s", fmt, exc)
                return True
            except Exception as exc:  # noqa: BLE001 - 恢复失败不覆盖发送结果
                log.warning("恢复 win32 剪贴板快照异常: %s", exc)
                return False
            finally:
                _close_clipboard_quietly(cb)

        if self._backend == "pyperclip" and self._text_backup is not None:
            pp = self._resolve_pp()
            if pp is None:
                return False
            if expected_texts or expected_written_files:
                try:
                    cur_val = pp.paste()
                except Exception as exc:  # noqa: BLE001 - 读取失败时跳过覆盖
                    log.debug("校验 pyperclip 当前文本失败，跳过恢复: %s", exc)
                    return False
                if not isinstance(cur_val, str):
                    return False
                norm_cur = _norm_clip_text(cur_val)
                norm_backup = _norm_clip_text(self._text_backup)
                if not expected_texts:
                    # 仅传入 expected_written_files（发图场景）：绝不覆写用户新复制的文本
                    if norm_cur != norm_backup:
                        log.info("发图期间纯文本剪贴板已被外部修改，放弃 pyperclip 覆写")
                    return False
                norm_expected = {_norm_clip_text(t) for t in expected_texts}
                if norm_cur == norm_backup:
                    return False
                if norm_cur not in norm_expected:
                    log.info("纯文本剪贴板已被外部修改，放弃恢复以免覆写用户新复制内容")
                    return False
            elif expected_written_text is not None or expected_written_texts or expected_written_files is not None:
                log.debug("预期写入内容均为空，放弃 pyperclip 覆写以免误伤用户剪贴板")
                return False
            try:
                pp.copy(self._text_backup)
                return True
            except Exception as exc:  # noqa: BLE001 - 恢复失败不覆盖发送结果
                log.debug("pyperclip 恢复纯文本剪贴板失败: %s", exc)
                return False
        return False


def get_user_idle_seconds() -> float:
    """检测本机键鼠空闲秒数，避免号主正在打字时分身抢焦点。"""
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return 999.0
    try:
        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            tick = windll.kernel32.GetTickCount()
            elapsed = (tick - lii.dwTime) & 0xFFFFFFFF
            return elapsed / 1000.0
    except (AttributeError, OSError, ctypes.ArgumentError, ValueError, TypeError) as exc:
        log.debug("读取键鼠空闲时间失败: %s", exc)
    return 999.0


def find_weixin_exe() -> str | None:
    for p in WEIXIN_DEFAULT_EXES:
        if os.path.isfile(p):
            return p
    return None


class WeChatTransport:
    """真实微信 4.x 收发器（读：SQLCipher4 本地库增量轮询；写：UIA 优先 / 坐标+OCR 兜底 + 数据库落库回读）。"""

    def __init__(self, cfg: Any) -> None:
        from wechatauto import MediaDownloader, WeChatDB
        from wechatauto.param import WxParam

        self.cfg = cfg
        WxParam.ALLOW_HOT_ACTIVATE = bool(cfg.get("wechat", "uia_hot_activate", True))
        self._send_lock = threading.Lock()
        self.db = WeChatDB()
        self.media_dl = MediaDownloader(self.db)
        info = self.db.get_self_info()
        self.self_wxid: str = info.get("username") or self.db.wxid
        self.self_nickname: str = info.get("nick_name") or ""
        self._gui = None
        self._contact_cache: list[dict] = []
        self._contact_cache_ts: float = 0.0
        self._contact_lock = threading.Lock()

    def resolve_contact(self, label: str) -> dict | None:
        """精确优先匹配备注名或昵称，返回 {wxid, nickname, remark, display_label}。"""
        hits = self.db.search_contact(label)
        if not hits:
            return None
        # 严格过滤群聊与公众号
        priv = [
            h for h in hits
            if h.get("username")
            and "@chatroom" not in h["username"]
            and not h["username"].startswith("gh_")
        ]
        if not priv:
            return None
        # 只接受精确匹配（备注名 / 昵称 / wxid），模糊命中一律拒绝，杜绝解析到同名的另一个人
        exact = (
            [h for h in priv if h.get("remark") == label]
            or [h for h in priv if h.get("nick_name") == label]
            or [h for h in priv if h.get("username") == label]
        )
        chosen = exact[0] if len(exact) == 1 else None
        if chosen is None:
            log.error("白名单名称「%s」无法唯一精确匹配（候选 %s），请改用唯一备注名或直接填 wxid", label, [h.get("username") for h in priv])
            return None
        return {
            "wxid": chosen["username"],
            "nickname": chosen.get("nick_name") or "",
            "remark": chosen.get("remark") or "",
            "display_label": chosen.get("remark") or chosen.get("nick_name") or label,
        }

    def _load_contact_index(self, force: bool = False) -> list[dict]:
        """一次性加载全量私聊通讯录 + 最近会话时间戳 + 拼音索引，实现毫秒级稳定搜索（支持千人级通讯录）。"""
        now = time.time()
        with self._contact_lock:
            if not force and self._contact_cache and (now - self._contact_cache_ts) < 300:
                return self._contact_cache

            lazy_pinyin: Any = None
            pinyin_style: Any = None
            try:
                from pypinyin import Style
                from pypinyin import lazy_pinyin as _lazy_pinyin

                lazy_pinyin = _lazy_pinyin
                pinyin_style = Style
            except ImportError:
                log.debug("未安装 pypinyin，跳过拼音索引生成")

            skip_exact = {
                "filehelper", "weixin", "fmessage", "medianote", "floatbottle",
                "newsapp", "mphelper", "qmessage", "qqmail", "tmessage", "weibo",
                "brandsessionholder", "notifymessage", self.self_wxid,
            }

            # 1. 拉取最近会话时间与摘要，让最近聊过天的人自动排在最前面
            sess_meta: dict[str, tuple[int, str]] = {}
            try:
                for s in self.db.get_sessions(limit=500):
                    u = s.get("username") or ""
                    if u:
                        ts_val = int(s.get("last_time") or s.get("last_timestamp") or 0)
                        sess_meta[u] = (ts_val, str(s.get("summary") or "")[:36])
            except _DB_ERRORS as e:
                log.warning("读取会话列表失败，继续加载通讯录: %s", e)

            # 2. 全量读取真实私聊好友（local_type=1 且未删除非公众号），并直接复用微信原生拼音索引列（~35ms 极速构建）
            raw_contacts: dict[str, dict] = {}
            for rel, path, _ in getattr(self.db, "_db_files", []):
                if os.path.basename(path) != "contact.db":
                    continue
                conn = self.db._open(rel)
                try:
                    cols = {r[1] for r in conn.execute("PRAGMA table_info(contact)").fetchall()}
                    sel_cols = ["username", "nick_name", "remark"]
                    for opt in ("alias", "local_type", "delete_flag", "verify_flag", "remark_quan_pin", "remark_pin_yin_initial", "quan_pin", "pin_yin_initial"):
                        sel_cols.append(opt if opt in cols else f"'' AS {opt}")
                    where_parts = ["username NOT LIKE '%@chatroom'", "username NOT LIKE '%@openim'", "username NOT LIKE 'gh_%'"]
                    if "local_type" in cols:
                        where_parts.append("local_type = 1")
                    if "delete_flag" in cols:
                        where_parts.append("delete_flag = 0")
                    if "verify_flag" in cols:
                        where_parts.append("verify_flag = 0")
                    sql = f"SELECT {', '.join(sel_cols)} FROM contact WHERE {' AND '.join(where_parts)}"
                    rows = conn.execute(sql).fetchall()
                    for r in rows:
                        u = str(r["username"] or "").strip()
                        if not u or u.startswith(("fake_", "chatroom")) or u in skip_exact:
                            continue
                        nick = str(r["nick_name"] or "").strip()
                        remark = str(r["remark"] or "").strip()
                        alias = str(r["alias"] or "").strip()
                        disp = remark or nick or alias or u
                        if not disp:
                            continue
                        py_full = f"{r['remark_quan_pin'] or ''} {r['quan_pin'] or ''}".strip().lower()
                        py_init = f"{r['remark_pin_yin_initial'] or ''} {r['pin_yin_initial'] or ''}".strip().lower()
                        if not py_full and lazy_pinyin is not None and pinyin_style is not None:
                            try:
                                base_str = f"{remark} {nick}".strip()
                                py_full = "".join(lazy_pinyin(base_str)).lower()
                                py_init = "".join(lazy_pinyin(base_str, style=pinyin_style.FIRST_LETTER)).lower()
                            except (ValueError, TypeError, RuntimeError) as exc:
                                log.debug("生成联系人 %s 拼音索引失败: %s", u, exc)
                        last_ts, summary = sess_meta.get(u, (0, ""))
                        raw_contacts[u] = {
                            "wxid": u,
                            "nickname": nick,
                            "remark": remark,
                            "alias": alias,
                            "display_label": disp,
                            "summary": summary,
                            "last_ts": last_ts,
                            "_py_full": py_full,
                            "_py_init": py_init,
                            "_search_blob": f"{remark} {nick} {alias} {u}".lower(),
                        }
                except _DB_ERRORS as e:
                    log.warning("全量加载 contact.db 异常: %s", e)
                finally:
                    conn.close()
                break

            # 补入仅在 session.db 出现但未出现在 contact 表的私聊会话
            for u, (last_ts, summary) in sess_meta.items():
                if (
                    u in raw_contacts
                    or "@chatroom" in u
                    or u.startswith(("gh_", "fake_"))
                    or u in skip_exact
                ):
                    continue
                raw_contacts[u] = {
                    "wxid": u,
                    "nickname": u,
                    "remark": "",
                    "alias": "",
                    "display_label": u,
                    "summary": summary,
                    "last_ts": last_ts,
                    "_py_full": "",
                    "_py_init": "",
                    "_search_blob": u.lower(),
                }

            items = list(raw_contacts.values())
            items.sort(key=lambda x: (x["last_ts"], 1 if x["remark"] else 0, x["display_label"]), reverse=True)
            self._contact_cache = items
            self._contact_cache_ts = now
            log.info("已构建微信全量私聊通讯录索引：%d 位联系人", len(items))
            return items

    @staticmethod
    def _format_recency(last_ts: int, now: float) -> tuple[int | None, str, bool]:
        if not last_ts or last_ts <= 0:
            return None, "长期未联", False
        diff = max(0.0, now - float(last_ts))
        days = int(diff // 86400)
        if diff < 300:
            return 0, "刚刚在聊", True
        if diff < 3600:
            return 0, f"{int(diff // 60)}分钟前", True
        if diff < 86400:
            return 0, f"{int(diff // 3600)}小时前", True
        if days == 1:
            return 1, "昨天", True
        if days <= 30:
            return days, f"{days}天前", True
        if days <= 90:
            return days, f"{days}天前", False
        return days, f"{days // 30}个月前", False

    def search_all_contacts(
        self,
        keyword: str = "",
        limit: int = 100,
        refresh: bool = False,
        recent_days: int | None = None,
    ) -> list[dict]:
        """支持备注、昵称、微信号、全拼与拼音首字母的高速模糊搜索；
        未输关键词且指定 recent_days 时，严格只返回最近正在活跃聊天的好友（过滤长期未联僵尸联系人）。
        """
        index = self._load_contact_index(force=refresh)
        now = time.time()
        kw = (keyword or "").strip().lower()
        cutoff = (now - recent_days * 86400) if (recent_days and recent_days > 0) else 0.0

        if not kw:
            if cutoff > 0:
                picked = [x for x in index if x["last_ts"] >= cutoff][:limit]
            else:
                picked = index[:limit]
        else:
            scored: list[tuple[int, int, dict]] = []
            for item in index:
                disp_l = item["display_label"].lower()
                nick_l = item["nickname"].lower()
                score = 0
                if disp_l == kw or nick_l == kw:
                    score = 100
                elif disp_l.startswith(kw) or nick_l.startswith(kw):
                    score = 80
                elif kw in item["_search_blob"]:
                    score = 60
                elif item["_py_init"] and kw in item["_py_init"]:
                    score = 45
                elif item["_py_full"] and kw in item["_py_full"]:
                    score = 35
                if score > 0:
                    if item["last_ts"] >= now - 30 * 86400:
                        score += 15
                    scored.append((score, item["last_ts"], item))
            scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
            picked = [t[2] for t in scored[:limit]]

        out: list[dict] = []
        for x in picked:
            days_since, rec_label, is_recent = self._format_recency(int(x["last_ts"] or 0), now)
            out.append({
                "wxid": x["wxid"],
                "nickname": x["nickname"],
                "remark": x["remark"],
                "alias": x["alias"],
                "display_label": x["display_label"],
                "summary": x["summary"],
                "last_ts": x["last_ts"],
                "days_since_last": days_since,
                "recency_label": rec_label,
                "is_recent_active": is_recent,
            })
        return out

    def total_contacts_count(self) -> int:
        return len(self._load_contact_index(force=False))

    def recent_contacts_count(self, days: int = 30) -> int:
        cutoff = time.time() - days * 86400
        return sum(1 for x in self._load_contact_index(force=False) if x["last_ts"] >= cutoff)

    def latest_seq(self, wxid: str) -> int:
        msgs = self.db.get_messages(wxid, limit=1)
        return int(msgs[0]["sort_seq"]) if msgs else 0

    def fetch_recent(self, wxid: str, limit: int = 20) -> list[dict]:
        rows = self.db.get_messages(wxid, limit=limit)
        rows.reverse()
        return rows

    def fetch_new(self, wxid: str, since_seq: int) -> list[dict]:
        return self.db.get_new_messages(wxid, since_seq=since_seq, limit=100)

    def is_ready_to_send(self) -> bool:
        try:
            if self._gui is not None and self._gui.is_alive():
                return True
        except Exception as exc:  # noqa: BLE001 - UIA 窗口句柄失效时可能抛 COM/Win32 异常
            log.debug("检测微信主窗状态异常，重置句柄: %s", exc)
            self._gui = None
        return False

    def ensure_wechat_awake(self) -> bool:
        """若微信未启动或在托盘，唤起 Weixin.exe 并绑定主窗（支持宽屏与竖屏 portrait 布局）。"""
        if self.is_ready_to_send():
            return True

        from wechatauto.guia import WeChatGUI

        try:
            self._gui = WeChatGUI()
            return True
        except Exception as exc:  # noqa: BLE001 - 初次探测失败后尝试拉起微信进程
            log.debug("首次绑定 WeChatGUI 失败: %s", exc)

        exe = find_weixin_exe()
        if exe:
            log.info("未检测到可见微信主窗，尝试唤起 Weixin.exe: %s", exe)
            try:
                subprocess.Popen([exe], close_fds=True)
            except OSError as e:
                log.warning("启动 Weixin.exe 失败: %s", e)
            for _ in range(12):
                time.sleep(1.0)
                try:
                    self._gui = WeChatGUI()
                    return True
                except Exception as exc:  # noqa: BLE001 - 轮询等待微信主窗就绪
                    log.debug("等待微信主窗就绪中: %s", exc)
        return False

    def _wait_user_idle(self) -> None:
        defer_s = float(self.cfg.get("wechat", "defer_when_user_active_sec", 3.5))
        if defer_s <= 0:
            return
        deadline = time.time() + 15.0
        while time.time() < deadline:
            if get_user_idle_seconds() >= defer_s:
                return
            time.sleep(0.8)

    def _resolve_self_wxid(self) -> str:
        """获取己方 wxid；为空或仅空白时尝试向 db 回查，绝不回退到 sender_id == 2 硬编码。"""
        current = str(self.self_wxid or "").strip()
        if current:
            self.self_wxid = current
            return current
        try:
            info = self.db.get_self_info() or {}
            cand = str(info.get("username") or getattr(self.db, "wxid", "") or "").strip()
            if cand:
                self.self_wxid = cand
                return cand
        except _DB_ERRORS as exc:
            log.warning("回查 self_wxid 失败: %s", exc)
        log.error("self_wxid 为空，无法安全校验消息发送方身份（已拒绝回退至 sender_id!=2）")
        return ""

    def _session_watermark(self, wxid: str) -> tuple[int, set[tuple[int, int, str]]]:
        """记录目标会话当前顶部消息的身份集合（含 shard），作为本次发送回读的门槛。"""
        try:
            rows = self.db.get_messages(wxid, limit=8) or []
        except _DB_ERRORS as exc:
            log.debug("读取会话水位失败 (wxid=%s): %s", wxid, exc)
            return 0, set()
        if not rows:
            return 0, set()
        seq = max(int(r.get("sort_seq") or 0) for r in rows)
        ids = {
            (int(r.get("sort_seq") or 0), int(r.get("local_id") or 0), str(r.get("shard") or ""))
            for r in rows
        }
        return seq, ids

    def _verify_landed(
        self,
        wxid: str,
        text: str,
        watermark: tuple[int, set[tuple[int, int, str]]],
        timeout: float = 8.0,
    ) -> bool:
        """只在目标 wxid 的会话里回读，按 sender_username 确认文本确实发给了正确的人。"""
        self_wxid = self._resolve_self_wxid()
        if not self_wxid:
            return False
        base_seq, seen_ids = watermark
        deadline = time.time() + timeout
        while True:
            try:
                rows = self.db.get_messages(wxid, limit=8) or []
            except _DB_ERRORS as exc:
                log.debug("回读文本消息失败 (wxid=%s): %s", wxid, exc)
                rows = []
            for m in rows:
                seq = int(m.get("sort_seq") or 0)
                ident = (seq, int(m.get("local_id") or 0), str(m.get("shard") or ""))
                if seq < base_seq or ident in seen_ids:
                    continue
                if (m.get("sender_username") or "") != self_wxid:
                    continue
                if (m.get("content") or "") == text:
                    return True
            if time.time() >= deadline:
                return False
            time.sleep(0.6)

    def _verify_image_landed(
        self,
        wxid: str,
        watermark: tuple[int, set[tuple[int, int, str]]],
        timeout: float = 8.0,
    ) -> bool:
        """只在目标 wxid 的会话里回读图片消息，彻底规避 vendor guia.py 模糊查找与 sender_id!=2。"""
        self_wxid = self._resolve_self_wxid()
        if not self_wxid:
            return False
        base_seq, seen_ids = watermark
        deadline = time.time() + timeout
        while True:
            try:
                rows = self.db.get_messages(wxid, limit=8) or []
            except _DB_ERRORS as exc:
                log.debug("回读图片消息失败 (wxid=%s): %s", wxid, exc)
                rows = []
            for m in rows:
                seq = int(m.get("sort_seq") or 0)
                ident = (seq, int(m.get("local_id") or 0), str(m.get("shard") or ""))
                if seq < base_seq or ident in seen_ids:
                    continue
                if (m.get("sender_username") or "") != self_wxid:
                    continue
                if m.get("type") == "图片":
                    return True
            if time.time() >= deadline:
                return False
            time.sleep(0.6)

    def send_text(self, wxid: str, display_label: str, text: str) -> tuple[bool, str]:
        """向指定联系人发送一条文本，带多格式剪贴板快照恢复 + 按 wxid 精确回读确认。"""
        if "@chatroom" in wxid:
            return False, "禁止向群聊发送"
        with self._send_lock:
            if not self._resolve_self_wxid():
                return False, "无法确定己方 wxid，已中止发送以避免无法校验或重复发送"
            if not self.ensure_wechat_awake() or self._gui is None:
                return False, "微信主窗口未就绪（可能未登录或锁屏）"
            self._wait_user_idle()
            watermark = self._session_watermark(wxid)
            snap = _ClipboardSnapshot()
            snap.save()
            try:
                # 驱动界面打开会话必须传备注名/昵称（搜索框不认 wxid），因此这里关掉 vendor 的模糊回读
                resp = self._gui.send_msg(text, who=display_label, verify=False)
                if not resp.is_success:
                    return False, str(resp.get("message") or "发送未确认")
            except Exception as e:  # noqa: BLE001 - 外部 GUI 发送边界，异常需重置句柄并返回错误
                self._gui = None
                return False, f"发送异常: {e}"
            finally:
                try:
                    snap.restore(
                        expected_written_text=text,
                        expected_written_texts=(text, display_label),
                    )
                except Exception as exc:  # noqa: BLE001 - 吞掉剪贴板恢复异常，绝不覆盖发送结果
                    log.warning("恢复剪贴板快照时发生未预期异常: %s", exc)
            if self._verify_landed(wxid, text, watermark):
                return True, "ok"
            return False, "发送器报告成功，但未在目标会话回读到该消息（疑似发错人或未落库），已停止后续动作"

    def send_image(self, wxid: str, display_label: str, image_path: Path) -> tuple[bool, str]:
        """向指定联系人发送图片，带多格式剪贴板快照恢复 + 自研精确 wxid 回读确认。"""
        if "@chatroom" in wxid:
            return False, "禁止向群聊发图"
        with self._send_lock:
            if not self._resolve_self_wxid():
                return False, "无法确定己方 wxid，已中止发送以避免无法校验或重复发送"
            if not self.ensure_wechat_awake() or self._gui is None:
                return False, "微信主窗口未就绪"
            self._wait_user_idle()
            watermark = self._session_watermark(wxid)
            abs_img = os.path.abspath(str(image_path))
            snap = _ClipboardSnapshot()
            snap.save()
            try:
                # 关掉 vendor verify，规避 guia.py:2650 模糊查联系人及 2665 行 sender_id != 2 缺陷
                resp = self._gui.send_image(str(image_path), who=display_label, verify=False)
                if not resp.is_success:
                    return False, str(resp.get("message") or "图片发送未确认")
            except Exception as e:  # noqa: BLE001 - 外部 GUI 发图边界，异常需重置句柄并返回错误
                self._gui = None
                return False, f"发图异常: {e}"
            finally:
                try:
                    snap.restore(
                        expected_written_files=[abs_img],
                        expected_written_texts=(display_label,),
                    )
                except Exception as exc:  # noqa: BLE001 - 吞掉剪贴板恢复异常，绝不覆盖发送结果
                    log.warning("发图后恢复剪贴板快照时发生未预期异常: %s", exc)
            if self._verify_image_landed(wxid, watermark):
                return True, "图片已发送并确认"
            return False, "图片发送器报告成功，但未在目标会话回读到该图片（疑似发错人或未落库），已停止后续动作"


class FakeTransport:
    """离线演练用内存传输层（完全复刻真实接口，用于自动化单测）。"""

    def __init__(self, self_wxid: str = "wxid_owner_me"):
        self.self_wxid = self_wxid
        self.self_nickname = "阿泽"
        self.contacts = {
            "老周": {"wxid": "wxid_demo_zhou", "nickname": "Zhou", "remark": "老周", "display_label": "老周"},
            "林夏": {"wxid": "wxid_demo_linxia", "nickname": "Summer", "remark": "林夏", "display_label": "林夏"},
        }
        self._seq = 100
        self._rows: dict[str, list[dict]] = {v["wxid"]: [] for v in self.contacts.values()}
        self.sent_log: list[tuple[str, str, str]] = []

    def resolve_contact(self, label: str) -> dict | None:
        if label in self.contacts:
            return self.contacts[label]
        for v in self.contacts.values():
            if v["wxid"] == label or v["nickname"] == label:
                return v
        return None

    def search_all_contacts(
        self,
        keyword: str = "",
        limit: int = 100,
        refresh: bool = False,
        recent_days: int | None = None,
    ) -> list[dict]:
        kw = (keyword or "").strip().lower()
        now = time.time()
        cutoff = (now - recent_days * 86400) if (recent_days and recent_days > 0 and not kw) else 0.0
        res = []
        for v in self.contacts.values():
            last_ts = int(v.get("last_ts") or now)
            if cutoff > 0 and last_ts < cutoff:
                continue
            if not kw or kw in v["display_label"].lower() or kw in v["nickname"].lower() or kw in v["wxid"].lower():
                days, lbl, is_rec = WeChatTransport._format_recency(last_ts, now)
                item: dict[str, Any] = dict(v)
                item.setdefault("summary", "")
                item["last_ts"] = last_ts
                item["days_since_last"] = days
                item["recency_label"] = lbl
                item["is_recent_active"] = is_rec
                res.append(item)
        res.sort(key=lambda x: x["last_ts"], reverse=True)
        return res[:limit]

    def total_contacts_count(self) -> int:
        return len(self.contacts)

    def recent_contacts_count(self, days: int = 30) -> int:
        now = time.time()
        cutoff = now - days * 86400
        return sum(1 for v in self.contacts.values() if int(v.get("last_ts") or now) >= cutoff)

    def inject_message(self, wxid: str, sender_wxid: str, content: str, mtype: str = "文本") -> dict:
        self._seq += 1
        row = {
            "local_id": self._seq,
            "sort_seq": self._seq,
            "type": mtype,
            "sender_username": sender_wxid,
            "content": content,
            "create_time": int(time.time()),
        }
        self._rows.setdefault(wxid, []).append(row)
        return row

    def latest_seq(self, wxid: str) -> int:
        rows = self._rows.get(wxid) or []
        return rows[-1]["sort_seq"] if rows else 0

    def fetch_recent(self, wxid: str, limit: int = 20) -> list[dict]:
        return (self._rows.get(wxid) or [])[-limit:]

    def fetch_new(self, wxid: str, since_seq: int) -> list[dict]:
        return [r for r in (self._rows.get(wxid) or []) if r["sort_seq"] > since_seq]

    def send_text(self, wxid: str, display_label: str, text: str) -> tuple[bool, str]:
        self.inject_message(wxid, self.self_wxid, text, "文本")
        self.sent_log.append((wxid, "text", text))
        return True, "ok"

    def send_image(self, wxid: str, display_label: str, image_path: Path) -> tuple[bool, str]:
        self.inject_message(wxid, self.self_wxid, f"[图片 {image_path.name}]", "图片")
        self.sent_log.append((wxid, "image", str(image_path)))
        return True, "ok"
