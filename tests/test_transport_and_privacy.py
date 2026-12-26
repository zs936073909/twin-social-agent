"""M1 单元测试：覆盖 transport.py、privacy.py、wx_parser.py、media_adapters.py 与 models.py。"""
from __future__ import annotations

import importlib
import struct
import sys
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
    is_valid_iso_date,
    normalize_iso_date,
    normalize_relation_type,
)
from twin.privacy import (
    DEFAULT_PRIVACY_CONFIG,
    PRIVACY_SYSTEM_NOTICE,
    normalize_privacy_config,
    redact_payload,
    redact_text,
    restore_payload,
)
from twin.transport import (
    CF_DIB,
    CF_HDROP,
    CF_UNICODETEXT,
    FakeTransport,
    WeChatTransport,
    _ClipboardSnapshot,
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
    wm = (10, {(10, 1)})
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
            2: b"handle_bitmap_must_skip",  # CF_BITMAP 易失效句柄，应跳过
        },
        seq=100,
    )
    snap = _ClipboardSnapshot(win32clipboard_mod=cb)
    assert snap.save() is True
    saved_fmts = {fmt for fmt, _ in snap._entries}
    assert saved_fmts == {CF_UNICODETEXT, CF_DIB, CF_HDROP, 49152}
    assert 2 not in saved_fmts

    # 校验 CF_HDROP 已打包为 DROPFILES 二进制头（pFiles=20, fWide=1）
    hdrop_payload = dict(snap._entries)[CF_HDROP]
    assert isinstance(hdrop_payload, bytes)
    pfiles, _, _, _, fwide = struct.unpack("<Illii", hdrop_payload[:20])
    assert pfiles == 20 and fwide == 1

    # 序号未变化 -> 正常恢复
    assert snap.restore() is True
    assert cb.empty_called == 1
    assert cb.store[CF_UNICODETEXT] == "原有文字"
    assert cb.store[CF_DIB] == b"dib_bytes_1234"
    assert 2 not in cb.store

    # 超过内存上限 -> 跳过超限格式但保留其余合法格式
    cb_big = _FakeWin32Clipboard(initial={CF_UNICODETEXT: "小文本", CF_DIB: b"x" * 2048}, seq=1)
    snap_small = _ClipboardSnapshot(max_bytes=256, win32clipboard_mod=cb_big)
    assert snap_small.save() is True
    assert [fmt for fmt, _ in snap_small._entries] == [CF_UNICODETEXT]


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
