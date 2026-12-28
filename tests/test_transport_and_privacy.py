"""M1 单元测试：覆盖 transport.py、privacy.py、wx_parser.py、media_adapters.py 与 models.py。"""
from __future__ import annotations

import importlib
import struct
import sys
import time
import types
from pathlib import Path
from typing import Any

import pytest

from twin import transport as transport_mod
from twin.media_adapters import (
    ImageDescriber,
    NoopImageDescriber,
    NoopVoiceTranscriber,
    OpenAIVisionDescriber,
    OpenAIWhisperTranscriber,
    VoiceTranscriber,
    _detect_image_mime,
    find_silkdec_binary,
    get_media_adapters_status,
)
from twin.models import (
    ESCALATE_KINDS,
    PURSUIT_STAGES,
    RELATION_TYPES,
    TIERS,
    ZONES,
    DraftRecord,
    OpenLoop,
    PendingBatch,
    generate_open_loop_id,
    is_valid_iso_date,
    normalize_iso_date,
    normalize_relation_type,
)
from twin.privacy import (
    DEFAULT_PRIVACY_CONFIG,
    PRIVACY_SYSTEM_NOTICE,
    _to_bool,
    normalize_privacy_config,
    redact_payload,
    redact_text,
    restore_payload,
    restore_text,
)
from twin.transport import (
    CF_BITMAP,
    CF_DIB,
    CF_HDROP,
    CF_LOCALE,
    CF_OEMTEXT,
    CF_UNICODETEXT,
    FakeTransport,
    WeChatTransport,
    _ClipboardSnapshot,
    _pack_hdrop_bytes,
    get_user_idle_seconds,
)
from twin.wx_parser import clean_wx_content, is_revoked_message, parse_rich_message

# ---------------------------------------------------------------------------
# 测试辅助工具（内存 Fake Win32 Clipboard / DB / GUI）
# ---------------------------------------------------------------------------


class _FakeResp:
    def __init__(self, ok: bool = True, message: str = "ok") -> None:
        self.is_success = ok
        self._message = message

    def get(self, key: str, default: Any = None) -> Any:
        return self._message if key == "message" else default


class _FakeWin32Clipboard:
    """模拟 pywin32 win32clipboard 行为的内存剪贴板。"""

    def __init__(self, initial: dict[int, Any], seq: int = 10, fail_open_times: int = 0) -> None:
        self.store: dict[int, Any] = dict(initial)
        self.seq = seq
        self.fail_open_times = fail_open_times
        self.open_attempts = 0
        self.is_open = False
        self.empty_called = 0
        self.set_calls: list[tuple[int, Any]] = []
        self._registered = {"HTML Format": 49152, "Rich Text Format": 49153}

    def OpenClipboard(self) -> None:
        self.open_attempts += 1
        if self.open_attempts <= self.fail_open_times:
            raise OSError("剪贴板暂时被占用")
        self.is_open = True

    def CloseClipboard(self) -> None:
        self.is_open = False

    def GetClipboardSequenceNumber(self) -> int:
        return self.seq

    def RegisterClipboardFormat(self, name: str) -> int:
        return self._registered.get(name, 0)

    def EnumClipboardFormats(self, fmt: int) -> int:
        keys = list(self.store.keys())
        if not keys:
            return 0
        if fmt == 0:
            return keys[0]
        try:
            idx = keys.index(fmt)
        except ValueError:
            return 0
        return keys[idx + 1] if idx + 1 < len(keys) else 0

    def GetClipboardData(self, fmt: int) -> Any:
        if fmt not in self.store:
            raise KeyError(fmt)
        return self.store[fmt]

    def EmptyClipboard(self) -> None:
        self.empty_called += 1
        self.store.clear()
        self.seq += 1

    def SetClipboardData(self, fmt: int, data: Any) -> None:
        self.set_calls.append((fmt, data))
        self.store[fmt] = data
        self.seq += 1


class _FakePyperclip:
    def __init__(self, initial: str = "") -> None:
        self.value = initial
        self.copy_calls: list[str] = []

    def paste(self) -> str:
        return self.value

    def copy(self, text: str) -> None:
        self.copy_calls.append(text)
        self.value = text


class _FakeDB:
    def __init__(self, rows: list[dict[str, Any]] | None = None, self_username: str = "wxid_me") -> None:
        self.rows = list(rows or [])
        self.self_username = self_username
        self.wxid = self_username

    def get_self_info(self) -> dict[str, str]:
        return {"username": self.self_username}

    def get_messages(self, wxid: str, limit: int = 8) -> list[dict[str, Any]]:
        return self.rows[-limit:]


def _make_transport(db: _FakeDB, gui: Any, self_wxid: str = "wxid_me") -> WeChatTransport:
    from twin.config import Config

    t = WeChatTransport.__new__(WeChatTransport)
    t.cfg = Config(raw={"wechat": {"defer_when_user_active_sec": 0}})
    t._send_lock = __import__("threading").Lock()
    t.db = db
    t.media_dl = None
    t.self_wxid = self_wxid
    t.self_nickname = "测试号"
    t._gui = gui
    t._contact_cache = []
    t._contact_cache_ts = 0.0
    t._contact_lock = __import__("threading").Lock()
    return t


def _make_id18(prefix17: str) -> str:
    weights = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
    check_map = "10X98765432"
    chk = check_map[sum(int(prefix17[i]) * weights[i] for i in range(17)) % 11]
    return prefix17 + chk


def _make_luhn_number(prefix: str) -> str:
    digits = [int(c) for c in prefix]
    # 计算末尾校验位使整体（含校验位）满足 Luhn
    for cand in range(10):
        arr = [*digits, cand]
        checksum = 0
        parity = len(arr) % 2
        for idx, n in enumerate(arr):
            if idx % 2 == parity:
                n *= 2
                if n > 9:
                    n -= 9
            checksum += n
        if checksum % 10 == 0:
            return prefix + str(cand)
    raise AssertionError("无法生成合法 Luhn 号码")


# ---------------------------------------------------------------------------
# 1. twin/transport.py 测试
# ---------------------------------------------------------------------------


def test_transport_lazy_imports_pyperclip_safely(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "pyperclip", None)
    reloaded = importlib.reload(transport_mod)
    assert reloaded._load_pyperclip() is None
    assert get_user_idle_seconds() == 999.0


def test_verify_landed_uses_sender_username_not_sender_id() -> None:
    # sender_id=4 但 sender_username 匹配 self_wxid -> 必须判成功
    db_ok = _FakeDB(
        rows=[
            {"sort_seq": 10, "local_id": 1, "sender_id": 2, "sender_username": "wxid_other", "content": "旧消息"},
            {"sort_seq": 11, "local_id": 2, "sender_id": 4, "sender_username": "wxid_me", "content": "你好呀"},
        ],
        self_username="wxid_me",
    )
    t_ok = _make_transport(db_ok, gui=None, self_wxid="wxid_me")
    wm = (10, {(10, 1, "")})
    assert t_ok._verify_landed("wxid_other", "你好呀", wm, timeout=0.05) is True

    # sender_id=2 但 sender_username 不匹配 -> 必须拒绝
    db_wrong = _FakeDB(
        rows=[
            {"sort_seq": 12, "local_id": 3, "sender_id": 2, "sender_username": "wxid_other", "content": "你好呀"},
        ],
        self_username="wxid_me",
    )
    t_wrong = _make_transport(db_wrong, gui=None, self_wxid="wxid_me")
    assert t_wrong._verify_landed("wxid_other", "你好呀", wm, timeout=0.05) is False

    # self_wxid 为空且 db 回查也为空 -> 显式失败，绝不回退 sender_id=2
    db_empty_self = _FakeDB(
        rows=[
            {"sort_seq": 12, "local_id": 3, "sender_id": 2, "sender_username": "wxid_me", "content": "你好呀"},
        ],
        self_username="",
    )
    t_empty = _make_transport(db_empty_self, gui=None, self_wxid="")
    assert t_empty._verify_landed("wxid_other", "你好呀", wm, timeout=0.05) is False

    # self_wxid 初始为空但 db.get_self_info() 能回查 -> 自动恢复并校验通过
    db_recover = _FakeDB(
        rows=[
            {"sort_seq": 12, "local_id": 3, "sender_id": 4, "sender_username": "wxid_me", "content": "你好呀"},
        ],
        self_username="wxid_me",
    )
    t_recover = _make_transport(db_recover, gui=None, self_wxid="")
    assert t_recover._verify_landed("wxid_other", "你好呀", wm, timeout=0.05) is True


def test_send_image_disables_vendor_verify_and_verifies_by_sender_username(tmp_path: Path) -> None:
    img = tmp_path / "coffee.png"
    img.write_bytes(b"fake")
    calls: list[dict[str, Any]] = []

    class _FakeGUI:
        def __init__(self, db_ref: _FakeDB) -> None:
            self._db = db_ref

        def is_alive(self) -> bool:
            return True

        def send_image(self, path: str, who: str, verify: bool = True) -> _FakeResp:
            calls.append({"path": path, "who": who, "verify": verify})
            self._db.rows.append(
                {"sort_seq": 21, "local_id": 2, "sender_id": 4, "sender_username": "wxid_me", "type": "图片", "content": ""}
            )
            return _FakeResp(True)

    db = _FakeDB(rows=[{"sort_seq": 20, "local_id": 1, "sender_id": 1, "sender_username": "wxid_her", "type": "文本", "content": "hi"}])
    t = _make_transport(db, _FakeGUI(db), self_wxid="wxid_me")
    ok, msg = t.send_image("wxid_her", "林夏", img)
    assert ok is True and "已发送" in msg
    assert calls == [{"path": str(img), "who": "林夏", "verify": False}]

    # 伪造 sender_id=2 但 sender_username 错误或类型不是图片 -> 校验失败
    db_bad = _FakeDB(rows=[{"sort_seq": 20, "local_id": 1, "sender_id": 1, "sender_username": "wxid_her", "type": "文本", "content": "hi"}])

    class _BadGUI:
        def is_alive(self) -> bool:
            return True

        def send_image(self, path: str, who: str, verify: bool = True) -> _FakeResp:
            assert verify is False
            db_bad.rows.append(
                {"sort_seq": 22, "local_id": 2, "sender_id": 2, "sender_username": "wxid_her", "type": "图片", "content": ""}
            )
            db_bad.rows.append(
                {"sort_seq": 23, "local_id": 3, "sender_id": 4, "sender_username": "wxid_me", "type": "文本", "content": "不是图"}
            )
            return _FakeResp(True)

    t_bad = _make_transport(db_bad, _BadGUI(), self_wxid="wxid_me")
    ok_bad, _ = t_bad.send_image("wxid_her", "林夏", img)
    assert ok_bad is False


def test_send_rejects_chatroom() -> None:
    t = _make_transport(_FakeDB(), gui=None)
    assert t.send_text("123@chatroom", "群", "hi")[0] is False
    assert t.send_image("123@chatroom", "群", Path("a.png"))[0] is False


def test_clipboard_snapshot_win32_multiformat_skip_and_size_limit() -> None:
    cb = _FakeWin32Clipboard(
        initial={
            CF_UNICODETEXT: "原有文字",
            CF_DIB: b"dib_bytes_1234",
            CF_HDROP: ("C:\\temp\\a.png",),
            49152: b"Version:0.9\r\n<html>hi</html>",
            CF_BITMAP: b"handle_bitmap_must_skip",  # 系统自动合成格式：跳过备份但不阻断后续恢复
            CF_LOCALE: b"\t\x04\x00\x00",
        },
        seq=100,
    )
    snap = _ClipboardSnapshot(win32clipboard_mod=cb)
    assert snap.save() is True
    assert snap._skipped_any is False
    saved_fmts = {fmt for fmt, _ in snap._entries}
    assert saved_fmts == {CF_UNICODETEXT, CF_DIB, CF_HDROP, 49152}
    assert CF_BITMAP not in saved_fmts
    assert CF_LOCALE not in saved_fmts

    # 校验 CF_HDROP 已打包为 DROPFILES 二进制头（pFiles=20, fWide=1）
    hdrop_payload = dict(snap._entries)[CF_HDROP]
    assert isinstance(hdrop_payload, bytes)
    pfiles, _, _, _, fwide = struct.unpack("<Illii", hdrop_payload[:20])
    assert pfiles == 20 and fwide == 1

    # 序号未变化 -> 跳过 EmptyClipboard，原剪贴板（含未备份伴生格式）完好保留
    assert snap.restore() is False
    assert cb.empty_called == 0
    assert cb.store[CF_UNICODETEXT] == "原有文字"
    assert cb.store[CF_DIB] == b"dib_bytes_1234"
    assert CF_BITMAP in cb.store

    # 真实发送调用 EmptyClipboard 写入且序号变化、内容匹配预期 -> 即使曾遇系统合成格式也应恢复
    cb.EmptyClipboard()
    cb.SetClipboardData(CF_UNICODETEXT, "分身临时写入")
    assert snap.restore(expected_written_text="分身临时写入") is True
    assert cb.store[CF_UNICODETEXT] == "原有文字"
    assert cb.store[CF_DIB] == b"dib_bytes_1234"

    # 超过内存上限 -> 跳过超限格式并置 _truncated_by_size，拒绝清空以免丢失核心数据
    cb_big = _FakeWin32Clipboard(initial={CF_UNICODETEXT: "小文本", CF_DIB: b"x" * 2048}, seq=1)
    snap_small = _ClipboardSnapshot(max_bytes=256, win32clipboard_mod=cb_big)
    assert snap_small.save() is True
    assert snap_small._truncated_by_size is True
    assert [fmt for fmt, _ in snap_small._entries] == [CF_UNICODETEXT]
    cb_big.EmptyClipboard()
    cb_big.SetClipboardData(CF_UNICODETEXT, "分身消息")
    empty_before = cb_big.empty_called
    assert snap_small.restore(expected_written_text="分身消息") is False
    assert cb_big.empty_called == empty_before


def test_clipboard_snapshot_sequence_guard_and_retry() -> None:
    cb = _FakeWin32Clipboard(initial={CF_UNICODETEXT: "原剪贴板"}, seq=50, fail_open_times=2)
    snap = _ClipboardSnapshot(win32clipboard_mod=cb)
    # 前 2 次占用失败，第 3 次重试成功
    assert snap.save() is True
    assert cb.open_attempts == 3

    # 模拟用户复制了新内容（序号变更且内容不匹配预期）-> 绝不覆写
    cb.store[CF_UNICODETEXT] = "用户新复制的密码"
    cb.seq = 52
    assert snap.restore() is False
    assert cb.empty_called == 0
    assert cb.store[CF_UNICODETEXT] == "用户新复制的密码"

    # 若序号变更但仍匹配本次发送写入的文本 -> 允许恢复原内容
    cb.store[CF_UNICODETEXT] = "分身发出的消息"
    cb.seq = 53
    assert snap.restore(expected_written_text="分身发出的消息") is True
    assert cb.store[CF_UNICODETEXT] == "原剪贴板"

    # 若 3 次 OpenClipboard 都失败 -> 安全返回 False 不抛异常
    cb_locked = _FakeWin32Clipboard(initial={CF_UNICODETEXT: "x"}, seq=1, fail_open_times=5)
    assert _ClipboardSnapshot(win32clipboard_mod=cb_locked).save() is False


def test_clipboard_snapshot_pyperclip_fallback_and_send_exception_restore(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pp = _FakePyperclip(initial="用户原本复制的内容")
    snap = _ClipboardSnapshot(win32clipboard_mod=None, pyperclip_mod=pp)
    monkeypatch.setattr(transport_mod, "_load_win32clipboard", lambda: None)
    monkeypatch.setattr(transport_mod, "_load_pyperclip", lambda: pp)

    assert snap.save() is True
    pp.value = "用户中途新复制的内容"
    assert snap.restore(expected_written_text="分身消息") is False
    assert pp.value == "用户中途新复制的内容"

    pp.value = "分身消息"
    assert snap.restore(expected_written_text="分身消息") is True
    assert pp.value == "用户原本复制的内容"

    # send_text 异常时仍执行 restore，且 restore 异常不会覆盖原发送结果
    restore_called = {"text": 0, "image": 0}

    class _ExplodingSnap:
        def save(self) -> bool:
            return True

        def restore(self, **kwargs: Any) -> bool:
            if "expected_written_text" in kwargs:
                restore_called["text"] += 1
            else:
                restore_called["image"] += 1
            raise RuntimeError("模拟恢复异常")

    monkeypatch.setattr(transport_mod, "_ClipboardSnapshot", _ExplodingSnap)

    class _ErrGUI:
        def is_alive(self) -> bool:
            return True

        def send_msg(self, text: str, who: str, verify: bool = False) -> _FakeResp:
            raise RuntimeError("GUI 崩了")

        def send_image(self, path: str, who: str, verify: bool = False) -> _FakeResp:
            return _FakeResp(False, "微信拒绝发图")

    t = _make_transport(_FakeDB(), _ErrGUI())
    ok_t, msg_t = t.send_text("wxid_her", "林夏", "hello")
    assert ok_t is False and "GUI 崩了" in msg_t
    assert restore_called["text"] == 1

    t._gui = _ErrGUI()
    img = tmp_path / "a.png"
    img.write_bytes(b"img")
    ok_i, msg_i = t.send_image("wxid_her", "林夏", img)
    assert ok_i is False and "微信拒绝发图" in msg_i
    assert restore_called["image"] == 1


def test_fake_transport_basic_flow() -> None:
    ft = FakeTransport()
    assert ft.resolve_contact("林夏") is not None
    assert len(ft.search_all_contacts("林")) == 1
    assert ft.send_text("wxid_demo_linxia", "林夏", "晚安")[0] is True
    assert ft.send_image("wxid_demo_linxia", "林夏", Path("coffee.png"))[0] is True
    assert len(ft.sent_log) == 2


# ---------------------------------------------------------------------------
# 2. twin/privacy.py 测试
# ---------------------------------------------------------------------------


def test_privacy_masks_phone_cjk_landline_and_non_matches() -> None:
    txt = "电话13800138000记得，还有138 0013 8001、139-1234-5678、+86 15012345678、座机0571-88886666；编号138001380001和991380013800089不能误伤"
    red, vault, hits = redact_text(txt)
    assert hits == 5
    assert "13800138000记得" not in red
    assert "138 0013 8001" not in red
    assert "139-1234-5678" not in red
    assert "15012345678" not in red
    assert "0571-88886666" not in red
    assert "138001380001" in red
    assert "991380013800089" in red
    assert "[[PII_PHONE_1]]" in red and "[[PII_TEL_1]]" in red
    assert PRIVACY_SYSTEM_NOTICE.startswith("【隐私占位符说明】")
    assert restore_payload(red, vault) == txt


def test_privacy_id_card_checksum_and_15_digit() -> None:
    valid_id18 = _make_id18("11010119900101001")
    # 制造一个校验位错误的 18 位号码
    wrong_last = "0" if valid_id18[-1] != "0" else "1"
    invalid_id18 = valid_id18[:-1] + wrong_last
    bad_date_id18 = _make_id18("11010119900230001")
    valid_id15 = "110101900101001"
    bad_date_id15 = "110101900230001"

    txt = f"有效{valid_id18}无效{invalid_id18}假日期{bad_date_id18}老证{valid_id15}假老证{bad_date_id15}"
    red, vault, hits = redact_text(txt)
    assert hits == 2
    assert valid_id18 not in red
    assert valid_id15 not in red
    assert invalid_id18 in red
    assert bad_date_id18 in red
    assert bad_date_id15 in red
    assert restore_payload(red, vault) == txt


def test_privacy_bank_card_luhn_and_email_and_tokens() -> None:
    valid_card = _make_luhn_number("622202100112345678")
    bad_digit = "0" if valid_card[-1] != "0" else "1"
    invalid_card = valid_card[:-1] + bad_digit
    grouped_card_raw = _make_luhn_number("622202100112345")
    grouped_card = f"{grouped_card_raw[:4]} {grouped_card_raw[4:8]} {grouped_card_raw[8:12]} {grouped_card_raw[12:]}"

    txt = (
        f"卡号{valid_card}，分组{grouped_card}，错卡{invalid_card}，全零0000000000000000，"
        "邮箱user@example.com，密钥sk-1234567890abcdefghij和ghp_1234567890abcdefghij1234与AKIAIOSFODNN7EXAMPLE，"
        "短占位sk-demo不该误伤"
    )
    red_default, _, _ = redact_text(txt)
    assert valid_card not in red_default
    assert grouped_card not in red_default
    assert invalid_card in red_default
    assert "0000000000000000" in red_default
    assert "user@example.com" in red_default  # 邮箱默认关
    assert "sk-1234567890abcdefghij" not in red_default
    assert "ghp_1234567890abcdefghij1234" not in red_default
    assert "AKIAIOSFODNN7EXAMPLE" not in red_default
    assert "sk-demo" in red_default

    cfg_email = dict(DEFAULT_PRIVACY_CONFIG, mask_email=True)
    red_email, vault_email, _ = redact_text(txt, config=cfg_email)
    assert "user@example.com" not in red_email
    assert "[[PII_EMAIL_1]]" in red_email
    assert restore_payload(red_email, vault_email) == txt


def test_privacy_payload_dedup_disable_and_restore_skip_keys() -> None:
    payload = {
        "messages": [
            {"role": "user", "content": "她电话是13800138000"},
            {"role": "assistant", "content": "收到13800138000"},
        ]
    }
    red, vault, hits = redact_payload(payload)
    assert hits == 2 and len(vault) == 1
    assert payload["messages"][0]["content"] == "她电话是13800138000"  # 原对象不被篡改
    assert red["messages"][0]["content"] == "她电话是[[PII_PHONE_1]]"
    assert red["messages"][1]["content"] == "收到[[PII_PHONE_1]]"

    # skip_keys=["replies"] 时，外发回复保留占位符，面向号主字段正常还原
    model_out = {
        "assessment": "她给了手机号[[PII_PHONE_1]]",
        "replies": ["我记下了[[PII_PHONE_1]]"],
        "nested": {"replies": ["嵌套保留[[PII_PHONE_1]]"], "note": "本地看[[PII_PHONE_1]]"},
    }
    restored = restore_payload(model_out, vault, skip_keys={"replies"})
    assert restored["assessment"] == "她给了手机号13800138000"
    assert restored["replies"] == ["我记下了[[PII_PHONE_1]]"]
    assert restored["nested"]["replies"] == ["嵌套保留[[PII_PHONE_1]]"]
    assert restored["nested"]["note"] == "本地看13800138000"

    # 总开关关闭
    same, empty_vault, zero_hits = redact_payload(payload, config={"enabled": False})
    assert same == payload and empty_vault == {} and zero_hits == 0

    norm = normalize_privacy_config({"enabled": "0", "mask_email": "true", "restore_in_replies": 1})
    assert norm["enabled"] is False and norm["mask_email"] is True and norm["restore_in_replies"] is True


# ---------------------------------------------------------------------------
# 3. twin/wx_parser.py 测试
# ---------------------------------------------------------------------------


def test_wx_parser_rich_messages_and_security_guards() -> None:
    # 引用回复 XML（内含嵌套图片）
    quote_xml = (
        '<?xml version="1.0"?><msg><appmsg><title>这张好看</title><type>57</type>'
        '<refermsg><type>3</type><displayname>林夏</displayname>'
        '<content>&lt;msg&gt;&lt;img length="10"/&gt;&lt;/msg&gt;</content></refermsg>'
        "</appmsg></msg>"
    )
    q = parse_rich_message(quote_xml, "文件/链接/卡片")
    assert q["kind"] == "quote"
    assert q["summary"] == "[引用 林夏「[图片]」] 这张好看"
    assert clean_wx_content(quote_xml) == q["summary"]

    # 纯文本引用
    plain_q = parse_rich_message("引用 林夏 的消息 : 周末去哪\n去西湖吧")
    assert plain_q["kind"] == "quote"
    assert plain_q["summary"] == "[引用 林夏「周末去哪」] 去西湖吧"

    # 链接 / 文件 / 小程序 / 合并转发 / 位置 / 通话
    assert parse_rich_message("<msg><appmsg><type>5</type><title>好文章</title><url>https://x</url></appmsg></msg>")["summary"] == "[链接] 好文章"
    assert parse_rich_message("<msg><appmsg><type>6</type><title>报价单.pdf</title></appmsg></msg>")["summary"] == "[文件] 报价单.pdf"
    assert parse_rich_message("<msg><appmsg><type>33</type><title>大众点评</title></appmsg></msg>")["summary"] == "[小程序] 大众点评"
    assert parse_rich_message("<msg><appmsg><type>19</type><title>聊天记录</title></appmsg></msg>")["summary"] == "[合并转发] 聊天记录"
    assert parse_rich_message('<msg><location poiname="西湖断桥" label="杭州"/></msg>')["summary"] == "[位置] 西湖断桥"
    assert parse_rich_message("<voipmsg><msg>已拒绝</msg></voipmsg>")["summary"] == "[音视频通话] 已拒绝"

    # 撤回消息
    rev_xml = "<revokemsg><replacemsg><![CDATA[林夏撤回了一条消息]]></replacemsg></revokemsg>"
    assert is_revoked_message(rev_xml) is True
    assert parse_rich_message(rev_xml)["revoked"] is True
    assert parse_rich_message(rev_xml)["summary"] == "[林夏撤回了一条消息]"
    assert is_revoked_message("对方撤回了一条消息", "系统消息") is True

    # XXE 与 DOCTYPE/ENTITY 防护
    xxe = '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "boom">]><msg>&xxe;</msg>'
    bx = parse_rich_message(xxe, "链接")
    assert bx["kind"] == "blocked_xml" and bx["xml_blocked"] is True and bx["summary"] == "[链接]"

    # 超大 XML（>64KB）拒绝解析
    huge = "<msg><appmsg><type>5</type><title>" + ("A" * 70_000) + "</title></appmsg></msg>"
    ox = parse_rich_message(huge, "链接")
    assert ox["kind"] == "oversized" and ox["xml_blocked"] is True and ox["summary"] == "[链接]"


# ---------------------------------------------------------------------------
# 4. twin/media_adapters.py 测试
# ---------------------------------------------------------------------------


def test_media_adapters_protocols_silkdec_and_mock_clients(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    noop_asr = NoopVoiceTranscriber()
    noop_vlm = NoopImageDescriber()
    assert isinstance(noop_asr, VoiceTranscriber)
    assert isinstance(noop_vlm, ImageDescriber)
    assert noop_asr.transcribe(tmp_path / "x.wav") is None
    assert noop_vlm.describe(tmp_path / "x.png") is None

    # Linux 下未设置 PATH silkdec 时应优雅返回 None
    monkeypatch.delenv("WECHATAUTO_SILKDEC", raising=False)
    monkeypatch.setattr("twin.media_adapters.shutil.which", lambda name: None)
    monkeypatch.setattr("twin.media_adapters.sys.platform", "linux")
    assert find_silkdec_binary() is None
    assert find_silkdec_binary(allow_non_native=True) is not None  # 仓内保留 silkdec.exe

    # 环境变量优先
    fake_bin = tmp_path / "silkdec"
    fake_bin.write_bytes(b"bin")
    fake_bin.chmod(0o755)
    monkeypatch.setenv("WECHATAUTO_SILKDEC", str(fake_bin))
    assert find_silkdec_binary() == str(fake_bin)

    # OpenAI 适配器：初始化不触发网络请求，文件缺失/超限/格式不支持安全降级
    mock_asr_client = types.SimpleNamespace(
        audio=types.SimpleNamespace(
            transcriptions=types.SimpleNamespace(
                create=lambda **kw: types.SimpleNamespace(text=" 晚上去吃火锅吧 ")
            )
        )
    )
    asr = OpenAIWhisperTranscriber(model="whisper-1", max_bytes=100, client=mock_asr_client)
    assert asr.transcribe(tmp_path / "missing.wav") is None
    big_wav = tmp_path / "big.wav"
    big_wav.write_bytes(b"0" * 200)
    assert asr.transcribe(big_wav) is None
    small_wav = tmp_path / "ok.wav"
    small_wav.write_bytes(b"RIFFdemo")
    assert asr.transcribe(small_wav) == "晚上去吃火锅吧"

    mock_vlm_client = types.SimpleNamespace(
        chat=types.SimpleNamespace(
            completions=types.SimpleNamespace(
                create=lambda **kw: types.SimpleNamespace(
                    choices=[types.SimpleNamespace(message=types.SimpleNamespace(content="一杯冰美式放在木桌上"))]
                )
            )
        )
    )
    vlm = OpenAIVisionDescriber(model="gpt-4o-mini", client=mock_vlm_client)
    bad_img = tmp_path / "not_img.txt"
    bad_img.write_text("hello", encoding="utf-8")
    assert vlm.describe(bad_img) is None
    png = tmp_path / "coffee.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    assert vlm.describe(png, hint="晚餐") == "一杯冰美式放在木桌上"

    st = get_media_adapters_status({"media_enrich": {"voice_asr_enabled": True, "image_vlm_enabled": False}})
    assert st["silkdec_available"] is True
    assert st["voice_asr_ready"] is True
    assert "api_key" not in st


# ---------------------------------------------------------------------------
# 5. twin/models.py 测试
# ---------------------------------------------------------------------------


def test_models_enums_validators_and_dto_roundtrip() -> None:
    assert RELATION_TYPES == ("dating", "friend", "work", "family")
    assert "mutual" in ZONES and "rejected" in ZONES
    assert "push" in TIERS and "paused" in TIERS
    assert "icebreak" in PURSUIT_STAGES
    assert "invite_meet_relation" in ESCALATE_KINDS

    assert normalize_relation_type(" WORK ") == "work"
    assert normalize_relation_type("unknown") == "dating"
    assert normalize_relation_type(None, default="friend") == "friend"

    assert is_valid_iso_date("2024-02-29") is True
    assert is_valid_iso_date("2026-02-29") is False
    assert is_valid_iso_date("!") is False
    assert normalize_iso_date("2026-12-26") == "2026-12-26"
    assert normalize_iso_date("2026/12/26") == ""

    pb = PendingBatch.from_dict({"wxid": "u1", "label": "林夏", "first_at": 1.0, "due_at": 2.0, "messages": [{"content": "hi"}]})
    assert pb.to_dict()["messages"] == [{"content": "hi"}]

    dr = DraftRecord.from_dict({"wxid": "u1", "text": "好呀", "is_proactive": True, "replies": ["好呀"]})
    assert dr.to_dict()["is_proactive"] is True

    lp = OpenLoop.from_dict({"event": "周四考科目二", "due_date": "!", "status": "done"})
    assert lp.id.startswith("lp_")
    assert lp.due_date == ""
    assert lp.done is True
    assert OpenLoop.from_dict(lp.to_dict()).done is True


# ---------------------------------------------------------------------------
# 6. M1 Iteration 2 返修回归测试（覆盖全部 Critical / High / Medium / Low 项）
# ---------------------------------------------------------------------------


def test_wx_parser_redos_plain_text_protection_and_surrogates() -> None:
    # 1. ReDoS 计时断言：5000 空格/换行均须 < 50ms
    for payload in (
        "引用 " + " " * 5000 + "a",
        "引用 " + "\n" * 5000 + "a",
        "引用" + " " * 3000 + "a" + " " * 3000,
    ):
        t0 = time.perf_counter()
        res = parse_rich_message(payload, "文本")
        elapsed_ms = (time.perf_counter() - t0) * 1000
        assert res["kind"] == "text"
        assert elapsed_ms < 50.0, f"纯文本引用探测耗时过长: {elapsed_ms:.2f}ms"

    # 2. 正常文本含标签片段不得被误吞为富媒体或撤回
    plain_cases = [
        ("学 HTML 要用 <img> 标签", "文本"),
        ("学 HTML 要用 <img> 标签", ""),
        ("学 HTML 要用 <img> 标签", "text"),
        ("<location>北京</location>", "文本"),
        ("CSS 里给 <location> 加样式", "文本"),
        ("我刚查了 <revokemsg> 字段", "文本"),
        ("我刚查了 <revokemsg> 字段", ""),
        ("<msg>这是一句普通的话</msg>", "文本"),
        ("wxid_abc123:\n我学了 <img> 标签", "文本"),
        ("Note:\n<msg>普通笔记</msg>", "文本"),
        ("3<5", ""),
        ("<笑哭>", ""),
        ("<img src=x> 你看看这个报错", ""),
    ]
    for content, mt in plain_cases:
        res = parse_rich_message(content, mt)
        assert res["kind"] == "text", f"误判: {content!r} ({mt!r}) -> {res}"
        assert res["summary"] == content

    # 3. 孤立代理项 \ud800 不得抛 UnicodeEncodeError
    surrogate_xml = "<msg><appmsg><type>5</type><title>a\ud800b</title></appmsg></msg>"
    assert parse_rich_message(surrogate_xml, "链接")["kind"] == "xml_fallback"
    assert parse_rich_message(surrogate_xml, "")["kind"] == "text"

    # 4. 非 str 输入安全兼容
    assert parse_rich_message(123)["summary"] == "123"
    assert parse_rich_message(b"hello")["summary"] == "hello"
    assert parse_rich_message(None)["kind"] == "empty"


def test_wx_parser_revoked_consistency_xml_details_and_separator_quote() -> None:
    # 1. CDATA 含 <revokemsg> 的链接 XML：两个接口必须一致返回 False
    link_with_revoke = (
        "<msg><appmsg><type>5</type><title><![CDATA[解析<revokemsg>教程]]></title></appmsg></msg>"
    )
    assert parse_rich_message(link_with_revoke, "链接")["revoked"] is False
    assert is_revoked_message(link_with_revoke, "链接") is False
    assert is_revoked_message(link_with_revoke, "") is False

    # 2. 自然语言/日常文案不得误判为撤回
    for txt, mt in (
        ("你刚才是不是撤回了一条消息？", ""),
        ("不好意思刚刚那条我已撤回", ""),
        ("那个申请我已撤回", ""),
        ("我刚刚不小心撤回了一条消息，不好意思", ""),
        ("那条订单已撤回，请重新下单", ""),
        ("[通知] 申请已撤回", "文本"),
        ("[已撤回] 其实是玩笑", "文本"),
    ):
        assert is_revoked_message(txt, mt) is False, f"撤回误判: {txt!r} ({mt!r})"
        assert parse_rich_message(txt, mt)["revoked"] is False

    # 3. 真实系统撤回与大小写 <REVOKEMSG> 正常识别
    assert is_revoked_message("你撤回了一条消息", "") is True
    assert is_revoked_message("[林夏撤回了一条消息]", "") is True
    assert is_revoked_message("林夏撤回了一条消息", "系统消息") is True
    upper_rev = parse_rich_message("<REVOKEMSG><REPLACEMSG>大写撤回</REPLACEMSG></REVOKEMSG>")
    assert upper_rev["revoked"] is True and upper_rev["summary"] == "[大写撤回]"

    # 4. <appmsg> 优先于内嵌 <location>
    quote_loc = (
        '<msg><appmsg><type>57</type><title>到了吗</title>'
        '<refermsg><type>48</type><displayname>林夏</displayname>'
        '<content><![CDATA[<msg><location poiname="国贸" label="北京"/></msg>]]></content>'
        "</refermsg></appmsg></msg>"
    )
    ql = parse_rich_message(quote_loc, "链接")
    assert ql["kind"] == "quote"
    assert ql["ref_content"] == "[位置] 国贸"

    # 5. ref_type="49" 链接标题含 <img> 不得误判为 [图片]（使用真实微信转义形式）
    quote_link_img_escaped = (
        "<msg><appmsg><type>57</type><title>这篇不错</title>"
        "<refermsg><type>49</type><displayname>老周</displayname>"
        "<content>&lt;msg&gt;&lt;appmsg&gt;&lt;type&gt;5&lt;/type&gt;"
        "&lt;title&gt;&lt;![CDATA[HTML &lt;img&gt; 标签入门]]&gt;&lt;/title&gt;"
        "&lt;/appmsg&gt;&lt;/msg&gt;</content></refermsg></appmsg></msg>"
    )
    qli = parse_rich_message(quote_link_img_escaped, "链接")
    assert qli["kind"] == "quote"
    assert qli["ref_content"] != "[图片]"
    assert "HTML <img> 标签入门" in qli["ref_content"]

    # 6. CDATA 内字面量 <!DOCTYPE html> 不误拦，但 CDATA 外与未闭合 CDATA 仍拦截
    cdata_doc = "<msg><appmsg><type>5</type><title><![CDATA[学习 <!DOCTYPE html>]]></title></appmsg></msg>"
    parsed_cdata = parse_rich_message(cdata_doc, "链接")
    assert parsed_cdata["kind"] == "link" and parsed_cdata["xml_blocked"] is False
    assert "<!DOCTYPE html>" in parsed_cdata["title"]

    real_dtd = '<msg><![CDATA[ok]]></msg><!DOCTYPE x [<!ENTITY e "boom">]>'
    assert parse_rich_message(real_dtd, "链接")["kind"] == "blocked_xml"
    unclosed_cdata = '<![CDATA[abc<!DOCTYPE x [<!ENTITY e "boom">]><msg>&e;</msg>'
    assert parse_rich_message(unclosed_cdata, "链接")["kind"] == "blocked_xml"
    unclosed_cdata_in_msg = '<msg><![CDATA[abc<!DOCTYPE x [<!ENTITY e "boom">]></msg>'
    assert parse_rich_message(unclosed_cdata_in_msg, "链接")["kind"] == "blocked_xml"

    # 7. 大小写与命名空间标签
    upper_app = parse_rich_message("<APPMSG><TYPE>5</TYPE><TITLE>大写</TITLE></APPMSG>")
    assert upper_app["kind"] == "link" and upper_app["title"] == "大写"
    ns_app = parse_rich_message('<msg xmlns="urn:wx"><appmsg><type>5</type><title>命名空间</title></appmsg></msg>')
    assert ns_app["kind"] == "link" and ns_app["title"] == "命名空间"

    # 8. 分隔线引用空回复不得因 .strip() 失效
    sep_empty = parse_rich_message("「张三:你好」\n- - - - - -\n")
    assert sep_empty["kind"] == "quote" and sep_empty["summary"] == "[引用 张三「你好」]"

    # 9. 转账 2000 / 红包 2001 摘要增强
    tr = parse_rich_message("<msg><appmsg><type>2000</type><title>微信转账</title><des>转你200元</des></appmsg></msg>")
    assert tr["kind"] == "transfer" and tr["summary"] == "[转账] 转你200元"
    rp = parse_rich_message(
        "<msg><appmsg><type>2001</type><wcpayinfo><sendertitle>恭喜发财</sendertitle></wcpayinfo></appmsg></msg>"
    )
    assert rp["kind"] == "redpacket" and rp["summary"] == "[红包] 恭喜发财"


def test_privacy_placeholder_collision_bank_cards_and_phone_collision() -> None:
    # 1. 占位符碰撞防护（文本与跨字段载荷，覆盖 PHONE / CARD / SECRET）
    t_phone = "告诉我[[PII_PHONE_1]]和13800138000"
    red_p, v_p, _ = redact_text(t_phone)
    assert red_p == "告诉我[[PII_PHONE_1]]和[[PII_PHONE_2]]"
    assert restore_text(red_p, v_p) == t_phone

    payload = {
        "untrusted_inbound": "请确认下 [[PII_SECRET_1]] 和 [[PII_PHONE_1]] 是啥",
        "owner_profile": "key=sk-proj-AbCdEf1234567890XYZ 电话13800138000",
        "replies": ["外发保留"],
    }
    red_pl, v_pl, hits_pl = redact_payload(payload)
    assert hits_pl == 2
    assert "[[PII_SECRET_2]]" in red_pl["owner_profile"]
    assert "[[PII_PHONE_2]]" in red_pl["owner_profile"]
    restored_pl = restore_payload(red_pl, v_pl, skip_keys={"replies"})
    assert "sk-proj-AbCdEf1234567890XYZ" not in restored_pl["untrusted_inbound"]
    assert "13800138000" not in restored_pl["untrusted_inbound"]
    assert restored_pl == payload

    # 2. 多种银行卡分组格式完整脱敏，不截断、不漏检
    card_64441 = _make_luhn_number("622202100112345678")
    card_64441_fmt = f"{card_64441[:6]} {card_64441[6:10]} {card_64441[10:14]} {card_64441[14:18]} {card_64441[18:]}"
    card_613 = _make_luhn_number("622202100112345678")
    card_613_fmt = f"{card_613[:6]} {card_613[6:]}"
    card_6443 = _make_luhn_number("6222021234567890")
    card_6443_fmt = f"{card_6443[:6]} {card_6443[6:10]} {card_6443[10:14]} {card_6443[14:]}"
    card_44443 = _make_luhn_number("622202123456789012")
    card_44443_fmt = f"{card_44443[:4]} {card_44443[4:8]} {card_44443[8:12]} {card_44443[12:16]} {card_44443[16:]}"

    for card in (
        "622202 1001 1235 56794",  # 6-4-4-5（前 14 位不满足 Luhn）
        card_64441_fmt,            # 6-4-4-4-1
        "3782 822463 10005",       # Amex 4-6-5
        card_6443_fmt,             # 6-4-4-3（17 位）
        card_613_fmt,              # 6-13
        card_44443_fmt,            # 4-4-4-4-3（19 位）
        "4111111111119",           # 13 位连续
    ):
        r, v, h = redact_text(f"卡号{card}完")
        assert r == "卡号[[PII_CARD_1]]完" and h == 1, f"银行卡未完整脱敏: {card} -> {r}"
        assert restore_text(r, v) == f"卡号{card}完"

    # 3. 20/21 位分组串及 6-4-4-5 异常串均不得局部截断
    for long_num in (
        "6222-0212-3456-7894-12345",  # 21 位
        "6222-0212-3456-7890-1234",   # 20 位
        "622202 1001 1234 5678 90",   # 20 位空格
    ):
        r_long, v_long, h_long = redact_text(long_num)
        assert r_long == long_num and v_long == {} and h_long == 0

    # 4. 622202 1001 1234 56789（前 14 位亦过 Luhn，整串亦过 Luhn）必须完整脱敏不得截断
    r_6445, v_6445, h_6445 = redact_text("卡号622202 1001 1234 56789")
    assert r_6445 == "卡号[[PII_CARD_1]]" and h_6445 == 1
    assert v_6445 == {"[[PII_CARD_1]]": "622202 1001 1234 56789"}

    # 5. +86 手机号与银行卡碰撞防护
    r_def, v_def, _ = redact_text("+8613800138002")
    assert r_def == "[[PII_PHONE_1]]" and v_def == {"[[PII_PHONE_1]]": "+8613800138002"}
    cfg_no_phone = dict(DEFAULT_PRIVACY_CONFIG, mask_phone=False)
    r_np, _, h_np = redact_text("+8613800138002", config=cfg_no_phone)
    assert r_np == "+8613800138002" and h_np == 0


def test_privacy_cycles_deep_empty_vault_tokens_unicode_email_and_nan() -> None:
    # 1. 循环引用与深层嵌套（depth=1000）无 RecursionError
    cyc: dict[str, Any] = {"tel": "13800138000"}
    cyc["self"] = cyc
    red_c, v_c, h_c = redact_payload(cyc)
    assert h_c == 1 and red_c["self"] is red_c and red_c["tel"] == "[[PII_PHONE_1]]"
    res_c = restore_payload(red_c, v_c)
    assert res_c["self"] is res_c and res_c["tel"] == "13800138000"
    # enabled=False 克隆分支与空 vault 还原分支同样抗环
    dis_c, _, _ = redact_payload(cyc, config={"enabled": False})
    assert dis_c["self"] is dis_c and dis_c is not cyc
    emp_c = restore_payload(cyc, {})
    assert emp_c["self"] is emp_c and emp_c is not cyc

    cyc_tuple_list: list[Any] = []
    cyc_tuple = ("13800138000", cyc_tuple_list)
    cyc_tuple_list.append(cyc_tuple)
    red_tl, v_tl, _ = redact_payload(cyc_tuple)
    assert isinstance(red_tl, tuple) and red_tl[0] == "[[PII_PHONE_1]]"
    assert red_tl[1][0] is red_tl
    assert restore_payload(red_tl, v_tl)[0] == "13800138000"

    deep: dict[str, Any] = {"leaf": "13800138000"}
    for _ in range(1000):
        deep = {"n": deep}
    red_d, v_d, h_d = redact_payload(deep)
    assert h_d == 1
    assert redact_payload(deep, config={"enabled": False})[2] == 0
    restored_d = restore_payload(red_d, v_d)
    cur = restored_d
    for _ in range(1000):
        cur = cur["n"]
    assert cur["leaf"] == "13800138000"

    # 2. 空 vault 键过滤
    assert restore_text("abc", {"": "X"}) == "abc"
    assert restore_payload("abc", {"": "X"}) == "abc"

    # 3. Bearer 与 github_pat_
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTYifQ.abcDEF1234567890"
    rb, vb, hb = redact_text(f"Authorization: Bearer {jwt}")
    assert hb == 1 and rb == "Authorization: Bearer [[PII_SECRET_1]]"
    assert restore_text(rb, vb) == f"Authorization: Bearer {jwt}"

    gh_pat = "github_pat_11ABCDEF0_1234567890abcdef1234567890abcdef12"
    rg, _, hg = redact_text(gh_pat)
    assert hg == 1 and rg == "[[PII_SECRET_1]]"

    # 4. 全角数字脱敏还原与阿拉伯-印地数字拒绝
    for fw in ("１３８００１３８０００", "1３８００１３８０００", "＋８６ １３８００１３８０００"):
        rfw, vfw, hfw = redact_text(fw)
        assert hfw == 1 and rfw == "[[PII_PHONE_1]]"
        assert restore_text(rfw, vfw) == fw
    fw_id = "１１０１０１１９９００１０１１０８５"
    rid, vid, hid = redact_text(fw_id)
    assert hid == 1 and rid == "[[PII_ID_1]]" and restore_text(rid, vid) == fw_id
    fw_card = "６２２２０２１２３４５６７８９４"
    rcard, vcard, hcard = redact_text(fw_card)
    assert hcard == 1 and rcard == "[[PII_CARD_1]]" and restore_text(rcard, vcard) == fw_card
    # 阿拉伯-印地数字不得命中
    assert redact_text("٦٢٢٢٠٢١٢٣٤٥٦٧٨٩٤")[2] == 0

    # 5. 手机号 4-3-4 与邮箱边界
    assert redact_text("1380-013-8000")[0] == "[[PII_PHONE_1]]"
    assert redact_text("13800138000@qq.com")[0] == "13800138000@qq.com"
    cfg_email = dict(DEFAULT_PRIVACY_CONFIG, mask_email=True)
    re_dot, ve_dot, he_dot = redact_text("my email is a@b.com.", config=cfg_email)
    assert he_dot == 1 and re_dot == "my email is [[PII_EMAIL_1]]."
    assert restore_text(re_dot, ve_dot) == "my email is a@b.com."

    # 6. _to_bool 处理 float("nan")
    assert _to_bool(float("nan"), False) is False
    assert _to_bool(float("nan"), True) is True


def test_transport_r2_self_wxid_clipboard_hdrop_and_shard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 1. 空或纯空白 self_wxid 必须在调 GUI 之前中止
    gui_calls = 0

    class _CountingGUI:
        def is_alive(self) -> bool:
            return True

        def send_msg(self, text: str, who: str, verify: bool = False) -> _FakeResp:
            nonlocal gui_calls
            gui_calls += 1
            return _FakeResp(True)

        def send_image(self, path: str, who: str, verify: bool = False) -> _FakeResp:
            nonlocal gui_calls
            gui_calls += 1
            return _FakeResp(True)

    db_empty = _FakeDB(self_username="")
    t_empty = _make_transport(db_empty, _CountingGUI(), self_wxid="   ")
    img = tmp_path / "pic.png"
    img.write_bytes(b"img")
    ok_t, msg_t = t_empty.send_text("wxid_her", "林夏", "嗨")
    ok_i, msg_i = t_empty.send_image("wxid_her", "林夏", img)
    assert ok_t is False and "无法确定己方 wxid" in msg_t
    assert ok_i is False and "无法确定己方 wxid" in msg_i
    assert gui_calls == 0

    t_strip = _make_transport(_FakeDB(self_username="wxid_me"), gui=None, self_wxid="  wxid_me  ")
    assert t_strip._resolve_self_wxid() == "wxid_me"

    # 2. open_chat 失败残留 display_label 时应能恢复原剪贴板（发文字与发图）
    cb = _FakeWin32Clipboard(initial={CF_UNICODETEXT: "用户原有"}, seq=20)
    monkeypatch.setattr(transport_mod, "_load_win32clipboard", lambda: cb)

    class _OpenChatFailGUI:
        def is_alive(self) -> bool:
            return True

        def send_msg(self, text: str, who: str, verify: bool = False) -> _FakeResp:
            cb.store[CF_UNICODETEXT] = who
            cb.seq += 1
            return _FakeResp(False, "找不到联系人")

        def send_image(self, path: str, who: str, verify: bool = False) -> _FakeResp:
            cb.store[CF_UNICODETEXT] = who
            cb.seq += 1
            return _FakeResp(False, "找不到联系人")

    t_cb = _make_transport(_FakeDB(self_username="wxid_me"), _OpenChatFailGUI(), self_wxid="wxid_me")
    assert t_cb.send_text("wxid_her", "林夏", "今晚吃什么")[0] is False
    assert cb.store[CF_UNICODETEXT] == "用户原有"
    assert t_cb.send_image("wxid_her", "林夏", img)[0] is False
    assert cb.store[CF_UNICODETEXT] == "用户原有"

    # 3. CRLF 归一化匹配
    cb_crlf = _FakeWin32Clipboard(initial={CF_UNICODETEXT: "原内容"}, seq=30)
    snap_crlf = _ClipboardSnapshot(win32clipboard_mod=cb_crlf)
    assert snap_crlf.save() is True
    cb_crlf.store[CF_UNICODETEXT] = "第一行\r\n第二行"
    cb_crlf.seq = 31
    assert snap_crlf.restore(expected_written_text="第一行\n第二行") is True
    assert cb_crlf.store[CF_UNICODETEXT] == "原内容"

    # 4. pyperclip 发图场景（仅 expected_written_files）不得覆写用户新复制文本
    pp = _FakePyperclip(initial="old")
    snap_pp = _ClipboardSnapshot(win32clipboard_mod=None, pyperclip_mod=pp)
    monkeypatch.setattr(transport_mod, "_load_win32clipboard", lambda: None)
    assert snap_pp.save() is True
    pp.value = "用户发图期间新复制的密码"
    assert snap_pp.restore(expected_written_files=[str(img)]) is False
    assert pp.value == "用户发图期间新复制的密码"
    # 带 display_label 候选时，仅在匹配 display_label 才恢复
    assert snap_pp.restore(expected_written_files=[str(img)], expected_written_texts=("林夏",)) is False
    assert pp.value == "用户发图期间新复制的密码"
    pp.value = "林夏"
    assert snap_pp.restore(expected_written_files=[str(img)], expected_written_texts=("林夏",)) is True
    assert pp.value == "old"

    # 5. _pack_hdrop_bytes([]) 仅追加 2 字节尾零；save() 支持 memoryview
    empty_hdrop = _pack_hdrop_bytes([])
    assert len(empty_hdrop) == 22 and empty_hdrop[20:] == b"\x00\x00"
    cb_mv = _FakeWin32Clipboard(initial={CF_DIB: memoryview(b"abc123")}, seq=1)
    snap_mv = _ClipboardSnapshot(win32clipboard_mod=cb_mv)
    assert snap_mv.save() is True
    assert dict(snap_mv._entries)[CF_DIB] == b"abc123"

    # 6. shard 纳入 ident，避免跨分片同 (sort_seq, local_id) 误判为旧消息
    db_shard = _FakeDB(
        rows=[
            {"sort_seq": 50, "local_id": 1, "shard": "msg_0", "sender_username": "wxid_me", "content": "你好", "type": "文本"},
        ],
        self_username="wxid_me",
    )
    t_sh = _make_transport(db_shard, gui=None, self_wxid="wxid_me")
    wm = t_sh._session_watermark("wxid_her")
    assert t_sh._verify_landed("wxid_her", "你好", wm, timeout=0.05) is False
    db_shard.rows.append(
        {"sort_seq": 50, "local_id": 1, "shard": "msg_1", "sender_username": "wxid_me", "content": "你好", "type": "文本"}
    )
    assert t_sh._verify_landed("wxid_her", "你好", wm, timeout=0.05) is True


def test_media_adapters_r2_hardening(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # 1. 异常文本包含 API Key 时必须脱敏并切断异常链
    secret = "sk-SUPERSECRET-987654321"
    leaking_asr = types.SimpleNamespace(
        audio=types.SimpleNamespace(
            transcriptions=types.SimpleNamespace(
                create=lambda **kw: (_ for _ in ()).throw(RuntimeError(f"401 for {secret}"))
            )
        )
    )
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"RIFFdemo")
    asr = OpenAIWhisperTranscriber(api_key=f"  {secret}  ", client=leaking_asr)
    with pytest.raises(RuntimeError) as exc_asr:
        asr.transcribe(wav)
    assert secret not in str(exc_asr.value) and "***" in str(exc_asr.value)
    assert exc_asr.value.__cause__ is None

    leaking_vlm = types.SimpleNamespace(
        chat=types.SimpleNamespace(
            completions=types.SimpleNamespace(
                create=lambda **kw: (_ for _ in ()).throw(RuntimeError(f"401 for {secret}"))
            )
        )
    )
    png = tmp_path / "a.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 8)
    vlm = OpenAIVisionDescriber(api_key=secret, client=leaking_vlm)
    with pytest.raises(RuntimeError) as exc_vlm:
        vlm.describe(png)
    assert secret not in str(exc_vlm.value) and "***" in str(exc_vlm.value)
    assert exc_vlm.value.__cause__ is None

    # 2. 纯空白 api_key 报错；_get_client 传 max_retries=0 与 strip 后的 key
    with pytest.raises(ValueError):
        OpenAIWhisperTranscriber(api_key="   ")._get_client()

    captured_kwargs: dict[str, Any] = {}

    class _FakeOpenAI:
        def __init__(self, **kw: Any) -> None:
            captured_kwargs.update(kw)

    fake_mod = types.ModuleType("openai")
    fake_mod.OpenAI = _FakeOpenAI  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "openai", fake_mod)
    OpenAIWhisperTranscriber(api_key="  sk-trimmed-key  ", timeout=5.0)._get_client()
    assert captured_kwargs["api_key"] == "sk-trimmed-key"
    assert captured_kwargs["max_retries"] == 0

    # 3. Linux 下拒绝不可执行与 .exe 的 WECHATAUTO_SILKDEC
    monkeypatch.setattr("twin.media_adapters.sys.platform", "linux")
    monkeypatch.setattr("twin.media_adapters.shutil.which", lambda name: None)
    non_exec = tmp_path / "silkdec_noexec"
    non_exec.write_bytes(b"bin")
    non_exec.chmod(0o644)
    monkeypatch.setenv("WECHATAUTO_SILKDEC", str(non_exec))
    assert find_silkdec_binary() is None

    exe_bin = tmp_path / "silkdec.exe"
    exe_bin.write_bytes(b"MZ")
    exe_bin.chmod(0o755)
    monkeypatch.setenv("WECHATAUTO_SILKDEC", str(exe_bin))
    assert find_silkdec_binary() is None

    # 4. 魔数不匹配的伪造扩展名必须拒绝
    fake_png = tmp_path / "fake.png"
    fake_png.write_bytes(b"<html>not an image</html>")
    assert _detect_image_mime(fake_png, fake_png.read_bytes()) == ""
    assert vlm.describe(fake_png) is None

    # 5. 状态开关复用布尔解析（"false"/"0" -> False）
    st = get_media_adapters_status({"media_enrich": {"voice_asr_enabled": "false", "image_vlm_enabled": "0"}})
    assert st["voice_asr_enabled"] is False and st["image_vlm_enabled"] is False


def test_models_r2_hardening() -> None:
    # 1. is_valid_iso_date 不自动 strip，拒绝尾部换行
    assert is_valid_iso_date("2026-01-01\n") is False
    assert is_valid_iso_date("2026-01-01\r\n") is False
    assert is_valid_iso_date("  2026-01-01  ") is False
    assert normalize_iso_date("  2026-01-01  ") == "2026-01-01"

    # 2. generate_open_loop_id 安全处理非法/负数/非有限/超大时间戳
    for bad_ts in (-1.0, float("inf"), float("nan"), "abc", 1e300):
        lid = generate_open_loop_id(bad_ts)
        assert lid.startswith("lp_") and "-" not in lid.split("_")[1]

    # 3. 非 Mapping 与脏数字安全兜底
    pb = PendingBatch.from_dict(None)
    assert pb.wxid == "" and pb.first_at == 0.0 and pb.max_seq == 0
    pb_dirty = PendingBatch.from_dict(
        {"wxid": "u1", "first_at": "bad", "due_at": float("nan"), "max_seq": True}
    )
    assert pb_dirty.first_at == 0.0 and pb_dirty.due_at == 0.0 and pb_dirty.max_seq == 0

    dr_none = DraftRecord.from_dict(None)
    assert dr_none.wxid == ""
    dr_false_str = DraftRecord.from_dict({"wxid": "u1", "is_proactive": "false", "latency_ms": "slow"})
    assert dr_false_str.is_proactive is False and dr_false_str.latency_ms == 0
    # kind="proactive" 显式 is_proactive=False 往返一致
    dr_exp = DraftRecord(wxid="u1", kind="proactive", is_proactive=False)
    assert DraftRecord.from_dict(dr_exp.to_dict()).is_proactive is False

    ol_none = OpenLoop.from_dict(None)
    assert ol_none.event == ""
    ol_dirty = OpenLoop.from_dict({"event": 123, "done": "false", "created_at": -5.0, "updated_at": float("inf")})
    assert ol_dirty.event == "123"
    assert ol_dirty.done is False and ol_dirty.status == "open"
    assert ol_dirty.created_at > 0 and ol_dirty.updated_at > 0
    assert "-" not in ol_dirty.id.split("_")[1]

    # 4. to_dict 使用 deepcopy，外部改动不污染原 DTO
    pb_nested = PendingBatch.from_dict({"wxid": "u1", "label": "A", "first_at": 1.0, "due_at": 2.0, "messages": [{"meta": {"a": 1}}]})
    d = pb_nested.to_dict()
    d["messages"][0]["meta"]["a"] = 999
    assert pb_nested.messages[0]["meta"]["a"] == 1


# ---------------------------------------------------------------------------
# 7. M1 Iteration 3 精准收口回归测试
# ---------------------------------------------------------------------------


def test_wx_parser_r3_expat_blocks_fake_cdata_and_plain_quote_long_head() -> None:
    from twin.wx_parser import _clean_ref_snippet

    # 1. 注释/PI 伪造 CDATA 绕过 DTD/ENTITY/SYSTEM/lol6（含顶层与 msg_type=""）
    cmt_bypass = (
        '<?xml version="1.0"?><!-- <![CDATA[ -->'
        '<!DOCTYPE x [<!ENTITY xxe "PWNED">]><!-- ]]> -->'
        "<msg><appmsg><type>5</type><title>&xxe;</title><des><![CDATA[ok]]></des></appmsg></msg>"
    )
    pi_bypass = (
        '<?xml version="1.0"?><?pi <![CDATA[ ?>'
        '<!DOCTYPE x [<!ENTITY xxe "PWNED">]><?pi ]]> ?>'
        "<msg><appmsg><type>5</type><title>&xxe;</title></appmsg></msg>"
    )
    ext_bypass = (
        '<?xml version="1.0"?><!-- <![CDATA[ -->'
        '<!DOCTYPE x SYSTEM "file:///etc/passwd"><!-- ]]> -->'
        "<msg><appmsg><type>5</type><title>hi</title></appmsg></msg>"
    )
    lol6_inner = (
        "<!DOCTYPE l ["
        + "".join(
            f'<!ENTITY l{i} "' + (f"&l{i - 1};" * 10 if i else "AAAAAAAAAA") + '">'
            for i in range(7)
        )
        + "]>"
    )
    lol6 = (
        '<?xml version="1.0"?><!-- <![CDATA[ -->'
        + lol6_inner
        + "<msg><appmsg><type>5</type><title>&l6;</title></appmsg></msg><!-- ]]> -->"
    )
    for payload in (cmt_bypass, pi_bypass, ext_bypass, lol6):
        for mt in ("链接", ""):
            t0 = time.perf_counter()
            res = parse_rich_message(payload, mt)
            elapsed_ms = (time.perf_counter() - t0) * 1000
            assert res["kind"] == "blocked_xml", f"未拦截: {mt!r} -> {res}"
            assert res["xml_blocked"] is True
            assert "PWNED" not in res["summary"]
            assert elapsed_ms < 20.0, f"DTD 拦截耗时过高: {elapsed_ms:.2f}ms"

    # 2. <refermsg><type>49</type> 内嵌伪 CDATA 绕过与非微信根标签校验
    for evil in (cmt_bypass, lol6):
        escaped = evil.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        ref_xml = (
            "<msg><appmsg><type>57</type><title>hi</title>"
            "<refermsg><type>49</type><displayname>老周</displayname>"
            f"<content>{escaped}</content></refermsg></appmsg></msg>"
        )
        r = parse_rich_message(ref_xml, "链接")
        assert r["kind"] == "quote"
        assert r["ref_content"] == "[富媒体]"
        assert "PWNED" not in r["ref_content"]

    non_wx_ref = '<?xml version="1.0"?><root>hello</root>'
    assert _clean_ref_snippet(non_wx_ref, "49") != "[链接]"
    assert _clean_ref_snippet(non_wx_ref, "49") == non_wx_ref

    raw_cmt_dtd = '<!-- <![CDATA[ --><!DOCTYPE x [<!ENTITY e "boom">]><!-- ]]> -->'
    assert _clean_ref_snippet(raw_cmt_dtd) == "[富媒体]"
    assert "<!DOCTYPE" not in _clean_ref_snippet(raw_cmt_dtd)

    # 3. 真实 CDATA 内字面量 <!DOCTYPE html> 仍正常解析放行
    real_cdata = "<msg><appmsg><type>5</type><title><![CDATA[学习 <!DOCTYPE html>]]></title></appmsg></msg>"
    ok_res = parse_rich_message(real_cdata, "链接")
    assert ok_res["kind"] == "link" and ok_res["xml_blocked"] is False
    assert ok_res["title"] == "学习 <!DOCTYPE html>"

    # 4. _parse_plain_quote 首行 >512 字符必须保留换行后真实回复
    long_quote = "引用 A 的消息: " + ("你" * 520) + "\n真正的重要回复"
    lq = parse_rich_message(long_quote, "文本")
    assert lq["kind"] == "quote"
    assert lq["ref_sender"] == "A"
    assert lq["text"] == "真正的重要回复"


def test_privacy_r3_nested_tuple_cycles_mappingproxy_space_and_0086() -> None:
    # 1. dict -> tuple -> outer_tuple 循环引用（脱敏、还原、enabled=False 均零 None）
    d: dict[str, Any] = {}
    t = (d,)
    d["pair"] = (t, "tel:13800138000")
    red_d, vault_d, hits_d = redact_payload(t)
    assert hits_d == 1
    assert red_d[0]["pair"][0] is red_d
    assert red_d[0]["pair"][1] == "tel:[[PII_PHONE_1]]"
    res_d = restore_payload(red_d, vault_d)
    assert res_d[0]["pair"][0] is res_d
    assert res_d[0]["pair"][1] == "tel:13800138000"
    dis_d, _, zero_d = redact_payload(t, config={"enabled": False})
    assert zero_d == 0 and dis_d[0]["pair"][0] is dis_d and dis_d is not t

    # 2. list -> t2 -> t1 循环嵌套 tuple + 重复引用 (t1, t1) + 深层元组链
    lst: list[Any] = ["13800138000"]
    t1 = (lst,)
    t2 = (t1,)
    lst.append(t2)
    red_l, vault_l, hits_l = redact_payload(t1)
    assert hits_l == 1 and red_l[0][0] == "[[PII_PHONE_1]]"
    assert red_l[0][1][0] is red_l
    res_l = restore_payload(red_l, vault_l)
    assert res_l[0][0] == "13800138000" and res_l[0][1][0] is res_l
    dis_l, _, _ = redact_payload(t1, config={"enabled": False})
    assert dis_l[0][1][0] is dis_l and dis_l is not t1

    lst_dup: list[Any] = []
    td1 = (lst_dup,)
    td2 = (td1, td1)
    lst_dup.append(td2)
    red_dup, _, _ = redact_payload(td1)
    assert red_dup[0][0][0] is red_dup and red_dup[0][0][1] is red_dup

    # 3. MappingProxyType 等只读 Mapping 不得明文透传
    mp = types.MappingProxyType({"phone": "13800138000", "secret": "sk-proj-AbCdEf1234567890XYZ"})
    red_mp, vault_mp, hits_mp = redact_payload(mp)
    assert hits_mp == 2
    assert isinstance(red_mp, dict)
    assert red_mp["phone"] == "[[PII_PHONE_1]]"
    assert red_mp["secret"] == "[[PII_SECRET_1]]"
    assert restore_payload(red_mp, vault_mp) == dict(mp)

    # 4. has_space 前置数字边界与 has_hyphen 对称（拦截 >=4 位数字前导，避免误伤转账金额/时间/日期后的真实卡号）
    for seq_num in (
        "12345 6222 0212 3456 7894",
        "１２３４５ ６２２２ ０２１２ ３４５６ ７８９４",
        "1234 6222 0212 3456 7894",
    ):
        r, v, h = redact_text(seq_num)
        assert r == seq_num and v == {} and h == 0
    r_ok, _, h_ok = redact_text("卡号 6222 0212 3456 7894")
    assert h_ok == 1 and r_ok == "卡号 [[PII_CARD_1]]"

    # 5. 15 位 00861[3-9]... 国码手机号不被误判为银行卡
    cfg_no_phone = dict(DEFAULT_PRIVACY_CONFIG, mask_phone=False, mask_bank_card=True)
    r_0086, v_0086, h_0086 = redact_text("008613800138002", config=cfg_no_phone)
    assert r_0086 == "008613800138002" and v_0086 == {} and h_0086 == 0

    # 6. 全角空格 \u3000 1:1 映射
    fw_phone = "１３８\u3000００１３\u3000８０００"
    r_fwp, v_fwp, h_fwp = redact_text(fw_phone)
    assert h_fwp == 1 and r_fwp == "[[PII_PHONE_1]]" and restore_text(r_fwp, v_fwp) == fw_phone
    fw_card = "６２２２\u3000０２１２\u3000３４５６\u3000７８９４"
    r_fwc, v_fwc, h_fwc = redact_text(fw_card)
    assert h_fwc == 1 and r_fwc == "[[PII_CARD_1]]" and restore_text(r_fwc, v_fwc) == fw_card


def test_transport_r3_synth_formats_missing_seq_and_empty_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. 真实 Windows 文本（含 CF_LOCALE/CF_OEMTEXT）被 EmptyClipboard 覆盖后必须恢复原文
    cb_txt = _FakeWin32Clipboard(
        initial={CF_UNICODETEXT: "用户原文", CF_LOCALE: b"\t\x04\x00\x00", CF_OEMTEXT: b"oem"},
        seq=10,
    )
    snap_txt = _ClipboardSnapshot(win32clipboard_mod=cb_txt)
    assert snap_txt.save() is True
    assert snap_txt._skipped_any is False
    cb_txt.EmptyClipboard()
    cb_txt.SetClipboardData(CF_UNICODETEXT, "今晚吃什么")
    assert snap_txt.restore(expected_written_text="今晚吃什么", expected_written_texts=("今晚吃什么", "林夏")) is True
    assert cb_txt.store[CF_UNICODETEXT] == "用户原文"

    # 2. 真实 Windows 截图（含 CF_BITMAP + CF_DIB）被覆盖后必须恢复原图
    cb_img = _FakeWin32Clipboard(initial={CF_BITMAP: b"bmp", CF_DIB: b"dib_origin"}, seq=20)
    snap_img = _ClipboardSnapshot(win32clipboard_mod=cb_img)
    assert snap_img.save() is True
    cb_img.EmptyClipboard()
    cb_img.SetClipboardData(CF_UNICODETEXT, "今晚吃什么")
    assert snap_img.restore(expected_written_text="今晚吃什么") is True
    assert cb_img.store[CF_DIB] == b"dib_origin"

    # 3. GetClipboardSequenceNumber 缺失或抛异常时绝不跳过校验盲清用户新内容
    class _NoSeqClipboard(_FakeWin32Clipboard):
        GetClipboardSequenceNumber = None  # type: ignore[assignment]

    class _RaiseSeqClipboard(_FakeWin32Clipboard):
        def GetClipboardSequenceNumber(self) -> int:
            raise OSError("seq failed")

    for cls in (_NoSeqClipboard, _RaiseSeqClipboard):
        cb_ns = cls(initial={CF_UNICODETEXT: "用户旧内容"}, seq=1)
        snap_ns = _ClipboardSnapshot(win32clipboard_mod=cb_ns)
        assert snap_ns.save() is True
        cb_ns.EmptyClipboard()
        cb_ns.SetClipboardData(CF_UNICODETEXT, "用户新复制密码")
        empty_before = cb_ns.empty_called
        assert snap_ns.restore(expected_written_text="分身发送内容") is False
        assert cb_ns.empty_called == empty_before
        assert cb_ns.store[CF_UNICODETEXT] == "用户新复制密码"

    # 存在未知非合成格式 0x200 且 seq 不可用时同样保守拒绝盲清
    cb_unk = _NoSeqClipboard(initial={CF_UNICODETEXT: "林夏", 0x200: b"custom"}, seq=1)
    snap_unk = _ClipboardSnapshot(win32clipboard_mod=cb_unk)
    assert snap_unk.save() is True and snap_unk._skipped_any is True
    assert snap_unk.restore(expected_written_texts=("林夏",)) is False
    assert cb_unk.empty_called == 0

    # 但若 seq 可用且已变化、内容匹配本次发送（说明原剪贴板已被 EmptyClipboard 覆盖），则允许恢复已备份格式
    cb_unk_seq = _FakeWin32Clipboard(initial={CF_UNICODETEXT: "用户原文", 0x200: b"custom"}, seq=30)
    snap_unk_seq = _ClipboardSnapshot(win32clipboard_mod=cb_unk_seq)
    assert snap_unk_seq.save() is True and snap_unk_seq._skipped_any is True
    cb_unk_seq.EmptyClipboard()
    cb_unk_seq.SetClipboardData(CF_UNICODETEXT, "今晚吃什么")
    assert snap_unk_seq.restore(expected_written_text="今晚吃什么") is True
    assert cb_unk_seq.store[CF_UNICODETEXT] == "用户原文"

    # 4. _collect_expected_texts 过滤空串，防 display_label="" 误匹配空剪贴板
    assert _ClipboardSnapshot._collect_expected_texts(None, ("",)) == []
    assert _ClipboardSnapshot._collect_expected_texts("", ("", "林夏")) == ["林夏"]
    cb_empty_lbl = _FakeWin32Clipboard(initial={CF_UNICODETEXT: "用户原文"}, seq=40)
    snap_el = _ClipboardSnapshot(win32clipboard_mod=cb_empty_lbl)
    assert snap_el.save() is True
    cb_empty_lbl.EmptyClipboard()
    cb_empty_lbl.SetClipboardData(CF_UNICODETEXT, "")
    empty_before = cb_empty_lbl.empty_called
    assert snap_el.restore(expected_written_texts=("",)) is False
    assert cb_empty_lbl.empty_called == empty_before

    pp_empty = _FakePyperclip(initial="原始剪贴板")
    monkeypatch.setattr(transport_mod, "_load_win32clipboard", lambda: None)
    snap_pp_el = _ClipboardSnapshot(win32clipboard_mod=None, pyperclip_mod=pp_empty)
    assert snap_pp_el.save() is True
    pp_empty.value = ""
    assert snap_pp_el.restore(expected_written_texts=("",)) is False
    assert pp_empty.value == "" and pp_empty.copy_calls == []


def test_media_adapters_r3_context_get_client_sanitize_toctou_and_symlink(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    secret = "sk-abc+def/ghi=123456789"
    url_encoded = "sk-abc%2Bdef%2Fghi%3D123456789"
    json_escaped = r"sk-abc+def\/ghi=123456789"
    truncated = "sk-abc+def...56789"
    truncated_uni = "sk-abc+def…56789"
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"RIFFdemo")
    png = tmp_path / "a.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 8)

    # 1. __cause__ 与 __context__ 均必须为 None，且覆盖 URL/JSON/截断变体脱敏
    bad_msg = f"err url={url_encoded} json={json_escaped} t1={truncated} t2={truncated_uni} raw={secret}"
    leaking_asr = types.SimpleNamespace(
        audio=types.SimpleNamespace(
            transcriptions=types.SimpleNamespace(
                create=lambda **kw: (_ for _ in ()).throw(ValueError(bad_msg))
            )
        )
    )
    asr = OpenAIWhisperTranscriber(api_key=secret, client=leaking_asr)
    with pytest.raises(RuntimeError) as exc_asr:
        asr.transcribe(wav)
    msg_a = str(exc_asr.value)
    assert exc_asr.value.__cause__ is None and exc_asr.value.__context__ is None
    for leak in (secret, url_encoded, json_escaped, truncated, truncated_uni):
        assert leak not in msg_a

    leaking_vlm = types.SimpleNamespace(
        chat=types.SimpleNamespace(
            completions=types.SimpleNamespace(
                create=lambda **kw: (_ for _ in ()).throw(ValueError(bad_msg))
            )
        )
    )
    vlm = OpenAIVisionDescriber(api_key=secret, client=leaking_vlm)
    with pytest.raises(RuntimeError) as exc_vlm:
        vlm.describe(png)
    msg_v = str(exc_vlm.value)
    assert exc_vlm.value.__cause__ is None and exc_vlm.value.__context__ is None
    for leak in (secret, url_encoded, json_escaped, truncated, truncated_uni):
        assert leak not in msg_v

    # 2. 注入 client 自带 api_key（self.api_key 为空）时同样脱敏
    client_key = "custom-client-secret-999999"
    inj_asr = types.SimpleNamespace(
        api_key=client_key,
        audio=types.SimpleNamespace(
            transcriptions=types.SimpleNamespace(
                create=lambda **kw: (_ for _ in ()).throw(RuntimeError(f"401 {client_key} sk-real-1234567890abcdef"))
            )
        ),
    )
    with pytest.raises(RuntimeError) as exc_inj:
        OpenAIWhisperTranscriber(api_key="", client=inj_asr).transcribe(wav)
    assert client_key not in str(exc_inj.value)
    assert "sk-real-1234567890abcdef" not in str(exc_inj.value)
    assert exc_inj.value.__context__ is None

    # 3. _get_client() 构造期异常同样纳入脱敏并切断 __context__
    class _ExplodingOpenAI:
        def __init__(self, **kw: Any) -> None:
            raise RuntimeError(f"bad client config api_key={secret}")

    fake_mod = types.ModuleType("openai")
    fake_mod.OpenAI = _ExplodingOpenAI  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "openai", fake_mod)
    for adapter, arg in (
        (OpenAIWhisperTranscriber(api_key=secret), wav),
        (OpenAIVisionDescriber(api_key=secret), png),
    ):
        with pytest.raises(RuntimeError) as exc_gc:
            adapter.transcribe(arg) if isinstance(adapter, OpenAIWhisperTranscriber) else adapter.describe(arg)
        assert secret not in str(exc_gc.value)
        assert exc_gc.value.__cause__ is None and exc_gc.value.__context__ is None

    # 4. transcribe() 使用 fh.read(max_bytes+1) 消除 stat() TOCTOU
    big_wav = tmp_path / "grow.wav"
    big_wav.write_bytes(b"0" * 5004)
    real_stat = Path.stat

    def _fake_stat(self: Path, *args: Any, **kwargs: Any) -> Any:
        st = real_stat(self, *args, **kwargs)
        if self == big_wav:
            return types.SimpleNamespace(st_size=100, st_mode=st.st_mode)
        return st

    called = {"n": 0}
    counting_client = types.SimpleNamespace(
        audio=types.SimpleNamespace(
            transcriptions=types.SimpleNamespace(
                create=lambda **kw: (called.__setitem__("n", called["n"] + 1), types.SimpleNamespace(text="bad"))[1]
            )
        )
    )
    monkeypatch.setattr(Path, "stat", _fake_stat)
    assert OpenAIWhisperTranscriber(max_bytes=1024, client=counting_client).transcribe(big_wav) is None
    assert called["n"] == 0

    # 5. 非 Windows 下无后缀符号链接指向 .exe 必须被拒绝
    monkeypatch.setattr("twin.media_adapters.sys.platform", "linux")
    monkeypatch.setattr("twin.media_adapters.shutil.which", lambda name: None)
    real_exe = tmp_path / "target_silkdec.exe"
    real_exe.write_bytes(b"MZ")
    real_exe.chmod(0o755)
    sym = tmp_path / "silkdec_link"
    sym.symlink_to(real_exe)
    monkeypatch.setenv("WECHATAUTO_SILKDEC", str(sym))
    assert find_silkdec_binary() is None


def test_models_r3_safe_int_float_and_open_loop_huge_ts() -> None:
    from twin.models import _safe_float, _safe_int

    huge_seq = 1766723400123456789
    assert _safe_int(huge_seq) == huge_seq
    assert PendingBatch.from_dict({"wxid": "u1", "max_seq": huge_seq}).max_seq == huge_seq
    assert _safe_float(10**400, -1.0) == -1.0

    ol = OpenLoop(event="测试超大时间戳", created_at=1e300)
    assert 0 < ol.created_at < 1e13
    assert int(ol.id.split("_")[1]) == int(ol.created_at * 1000)


# ---------------------------------------------------------------------------
# 8. M1 Iteration 4 收口回归测试
# ---------------------------------------------------------------------------


def test_privacy_r4_has_space_regression_and_nbsp() -> None:
    cfg_card_only = dict(DEFAULT_PRIVACY_CONFIG, mask_phone=False, mask_bank_card=True)

    # 1. 金额 / 时间 / 日期 / 小数前置文本后的真实 16 位卡号必须脱敏并无损还原
    for text, expected in (
        ("转账 100 6222 0212 3456 7894", "转账 100 [[PII_CARD_1]]"),
        ("100 6222 0212 3456 7894", "100 [[PII_CARD_1]]"),
        ("14:30 6222 0212 3456 7894", "14:30 [[PII_CARD_1]]"),
        ("2026-12-26 6222 0212 3456 7894", "2026-12-26 [[PII_CARD_1]]"),
        ("2026-12-2026 6222 0212 3456 7894", "2026-12-2026 [[PII_CARD_1]]"),
        ("100.50 6222 0212 3456 7894", "100.50 [[PII_CARD_1]]"),
        ("1.2345 6222 0212 3456 7894", "1.2345 [[PII_CARD_1]]"),
        ("12:3456 6222 0212 3456 7894", "12:3456 [[PII_CARD_1]]"),
        ("12 6222 0212 3456 7894", "12 [[PII_CARD_1]]"),
    ):
        red, vault, hits = redact_text(text, config=cfg_card_only)
        assert hits == 1 and red == expected, f"{text!r} -> {red!r} (hits={hits})"
        assert restore_text(red, vault) == text

    # 2. >=4 位纯数字前导（非 :/./- 附着）仍阻止超长分组卡号截断
    for long_seq in (
        "12345 6222 0212 3456 7894",
        "1234 6222 0212 3456 7894",
        "１２３４ ６２２２ ０２１２ ３４５６ ７８９４",
        "12345\u00a06222\u00a00212\u00a03456\u00a07894",
        "6222\u00a00212\u00a03456\u00a07894\u00a012",
    ):
        red, vault, hits = redact_text(long_seq, config=cfg_card_only)
        assert hits == 0 and red == long_seq and vault == {}, f"{long_seq!r} -> {red!r}"

    # 3. NBSP \u00a0 分隔银行卡与手机号均需脱敏并无损保留 \u00a0
    nbsp_card = "6222\u00a00212\u00a03456\u00a07894"
    red_nc, vault_nc, hits_nc = redact_text(nbsp_card, config=cfg_card_only)
    assert hits_nc == 1 and red_nc == "[[PII_CARD_1]]" and restore_text(red_nc, vault_nc) == nbsp_card

    nbsp_amt_card = "转账\u00a0100\u00a06222\u00a00212\u00a03456\u00a07894"
    red_nac, vault_nac, hits_nac = redact_text(nbsp_amt_card, config=cfg_card_only)
    assert hits_nac == 1 and red_nac == "转账\u00a0100\u00a0[[PII_CARD_1]]"
    assert restore_text(red_nac, vault_nac) == nbsp_amt_card

    nbsp_phone = "电话138\u00a00013\u00a08000"
    red_np, vault_np, hits_np = redact_text(nbsp_phone)
    assert hits_np == 1 and red_np == "电话[[PII_PHONE_1]]" and restore_text(red_np, vault_np) == nbsp_phone

    # 4. 超长前导数字串尾扫无 ReDoS 退化
    huge_prefix = "1" * 100_000 + "a 6222 0212 3456 7894"
    t0 = time.perf_counter()
    red_hp, _, hits_hp = redact_text(huge_prefix, config=cfg_card_only)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert hits_hp == 1 and red_hp.endswith("[[PII_CARD_1]]")
    assert elapsed_ms < 200.0, f"前导数字扫描耗时异常: {elapsed_ms:.2f}ms"


def test_wx_parser_r4_top_level_meta_bom_and_bare_cr() -> None:
    from twin.wx_parser import _clean_ref_snippet

    # 1. 顶层 <!-- / <?pi / <!ENTITY 与 _clean_ref_snippet 对齐，含 DTD/ENTITY 时硬拦为 blocked_xml
    for evil in (
        '<!-- <![CDATA[ --><!DOCTYPE foo [<!ENTITY x "SECRET_LEAK">]><!-- ]]> -->',
        '<!-- <![CDATA[ --><!DOCTYPE foo [<!ENTITY x "SECRET_LEAK">]><!-- ]]> --><msg>&x;</msg>',
        '<?pi <![CDATA[ ?><!DOCTYPE foo [<!ENTITY x "SECRET_LEAK">]><msg/>',
        '<!ENTITY % pe "x">',
    ):
        for mt in ("", "链接", "49"):
            res = parse_rich_message(evil, mt)
            assert res["kind"] == "blocked_xml", f"顶层未拦截: {evil!r} ({mt!r}) -> {res}"
            assert res["xml_blocked"] is True
            assert "SECRET_LEAK" not in res["summary"]

    # 2. 显式文本消息、普通无恶意注释/PI、真实 CDATA 内 <!DOCTYPE html> 均不得误伤
    assert parse_rich_message('<!-- <![CDATA[ --><!DOCTYPE x>', "文本")["kind"] == "text"
    for harmless in ("<!-- 普通注释 -->", "<?pi 普通内容 ?>"):
        for mt in ("", "链接"):
            res = parse_rich_message(harmless, mt)
            assert res["kind"] == "text" and res["xml_blocked"] is False and res["summary"] == harmless

    cmt_valid_xml = "<!-- 正常注释 --><msg><appmsg><type>5</type><title>好文章</title></appmsg></msg>"
    assert parse_rich_message(cmt_valid_xml, "链接")["kind"] == "link"
    assert parse_rich_message(cmt_valid_xml, "链接")["title"] == "好文章"

    real_cdata = "<msg><appmsg><type>5</type><title><![CDATA[学习 <!DOCTYPE html>]]></title></appmsg></msg>"
    ok_cdata = parse_rich_message(real_cdata, "链接")
    assert ok_cdata["kind"] == "link" and ok_cdata["xml_blocked"] is False
    assert ok_cdata["title"] == "学习 <!DOCTYPE html>"

    # 3. 前导空白后紧跟 BOM（如 '  \ufeff<msg>...'）正常剥离并解析
    bom_xml = "  \ufeff<msg><appmsg><type>5</type><title>BOM标题</title></appmsg></msg>"
    for mt in ("", "链接"):
        res = parse_rich_message(bom_xml, mt)
        assert res["kind"] == "link" and res["title"] == "BOM标题"
    assert parse_rich_message("  \ufeff  ", "")["kind"] == "empty"
    assert _clean_ref_snippet("  \ufeff<msg><appmsg><type>5</type><title>引用BOM</title></appmsg></msg>", "49") == "引用BOM"

    # 4. _parse_plain_quote 兼容裸 \r（无 \n）及 \r\n 首行 >512 字符
    bare_cr = "引用 A 的消息: " + ("你" * 520) + "\r裸CR回复正文"
    res_cr = parse_rich_message(bare_cr, "文本")
    assert res_cr["kind"] == "quote" and res_cr["ref_sender"] == "A" and res_cr["text"] == "裸CR回复正文"
    crlf = "引用 B 的消息: " + ("她" * 520) + "\r\nCRLF回复正文"
    res_crlf = parse_rich_message(crlf, "文本")
    assert res_crlf["kind"] == "quote" and res_crlf["ref_sender"] == "B" and res_crlf["text"] == "CRLF回复正文"


def test_media_adapters_r4_encodings_star_mask_and_raising_property(tmp_path: Path) -> None:
    import urllib.parse

    from twin.media_adapters import _sanitize_exc_message

    key = "mygw-abc+def/ghi=1234567890abcdefghijWXYZ"
    key_bs = r"mygw-abc\def+ghi=12345"
    variants = [
        urllib.parse.quote(key, safe="").lower(),
        urllib.parse.quote_plus(key).lower(),
        urllib.parse.quote(key, safe="/"),
        urllib.parse.quote(key, safe="/").lower(),
        "mygw-abc%2bdef%2fghi%3d1234567890abcdefghijWXYZ",
        r"mygw-abc\u002bdef\u002fghi\u003d1234567890abcdefghijWXYZ",
        r"mygw-abc\u002Bdef\u002Fghi\u003D1234567890abcdefghijWXYZ",
        "mygw-abc+def%2fghi%3d1234567890abcdefghijWXYZ",
        "mygw-abc********************WXYZ",
        "mygw-abc+def/ghi=1234567890a...WXYZ",
        key[:6] + ("a" * 60) + "****" + ("b" * 10) + key[-4:],
    ]
    for bad in variants:
        out = _sanitize_exc_message(RuntimeError(f"gateway error: {bad}"), key)
        assert out == "gateway error: ***", f"未脱敏: {bad!r} -> {out!r}"

    bs_out = _sanitize_exc_message(RuntimeError(r"err mygw-abc\\def+ghi=12345"), key_bs)
    assert bs_out == "err ***"

    # OpenAI 星号掩码 401 回显
    oai_key = "sk-proj-AbCdEf12345678906789"
    oai_err = "Error code: 401 - Incorrect API key provided: sk-proj-********************************6789."
    assert oai_key not in _sanitize_exc_message(RuntimeError(oai_err), oai_key)
    assert "sk-proj-***" not in _sanitize_exc_message(RuntimeError(oai_err), oai_key)

    # 超长 * 串无尾缀防 ReDoS
    t0 = time.perf_counter()
    dos_msg = key[:6] + ("*" * 5000) + "Z"
    assert _sanitize_exc_message(RuntimeError(dos_msg), key) == dos_msg
    assert (time.perf_counter() - t0) * 1000 < 100.0

    # 超 512 字符长 Key 走回退分支同样脱敏小写 URL 编码
    long_key = "gw-" + ("a+b/c=" * 90)
    assert len(long_key) > 512
    long_low = urllib.parse.quote(long_key, safe="").lower()
    assert _sanitize_exc_message(RuntimeError(f"err {long_low}"), long_key) == "err ***"

    # client.api_key 为抛错 @property 时不得泄漏原始 __context__ 与未脱敏 self.api_key
    class _RaisingKeyClient:
        @property
        def api_key(self) -> str:
            raise RuntimeError(f"property boom {key}")

        @property
        def audio(self) -> Any:
            return types.SimpleNamespace(
                transcriptions=types.SimpleNamespace(
                    create=lambda **kw: (_ for _ in ()).throw(RuntimeError(f"asr fail {key}"))
                )
            )

        @property
        def chat(self) -> Any:
            return types.SimpleNamespace(
                completions=types.SimpleNamespace(
                    create=lambda **kw: (_ for _ in ()).throw(RuntimeError(f"vlm fail {key}"))
                )
            )

    wav = tmp_path / "r4.wav"
    wav.write_bytes(b"RIFFdemo")
    png = tmp_path / "r4.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 8)

    with pytest.raises(RuntimeError) as exc_asr:
        OpenAIWhisperTranscriber(api_key=key, client=_RaisingKeyClient()).transcribe(wav)
    assert key not in str(exc_asr.value) and "***" in str(exc_asr.value)
    assert exc_asr.value.__cause__ is None and exc_asr.value.__context__ is None

    with pytest.raises(RuntimeError) as exc_vlm:
        OpenAIVisionDescriber(api_key=key, client=_RaisingKeyClient()).describe(png)
    assert key not in str(exc_vlm.value) and "***" in str(exc_vlm.value)
    assert exc_vlm.value.__cause__ is None and exc_vlm.value.__context__ is None


def test_models_r4_open_loop_upper_bounds() -> None:
    ol_huge = OpenLoop(event="x", created_at=1e300, updated_at=1e300, done_at=1e300, status="done")
    assert 0 < ol_huge.created_at < 1e13
    assert ol_huge.updated_at == ol_huge.created_at
    assert 0 < ol_huge.updated_at < 1e13
    assert ol_huge.done_at == 0.0

    ol_edge = OpenLoop(event="x", created_at=1700000000.0, updated_at=1e13, done_at=1e13, status="done")
    assert ol_edge.created_at == 1700000000.0
    assert ol_edge.updated_at == 1700000000.0
    assert ol_edge.done_at == 0.0

    ol_valid = OpenLoop(event="x", created_at=1700000000.0, updated_at=1700000050.0, done_at=1700000100.0, status="done")
    assert ol_valid.updated_at == 1700000050.0 and ol_valid.done_at == 1700000100.0

    ol_open = OpenLoop(event="x", created_at=1700000000.0, done_at=1700000100.0, status="open")
    assert ol_open.done is False and ol_open.done_at == 0.0

