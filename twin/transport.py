"""微信收发传输层：封装 fork 后的 wechatauto_fork，补齐托盘唤醒、键鼠避让、剪贴板保护与发送回读校验。"""
from __future__ import annotations

import ctypes
import logging
import os
import subprocess
import threading
import time
from ctypes import wintypes
from pathlib import Path

import pyperclip

log = logging.getLogger("twin.transport")

WEIXIN_DEFAULT_EXES = [
    r"C:\Program Files\Tencent\Weixin\Weixin.exe",
    r"D:\Program Files\Tencent\Weixin\Weixin.exe",
    r"C:\Program Files (x86)\Tencent\WeChat\WeChat.exe",
]


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


def get_user_idle_seconds() -> float:
    """检测本机键鼠空闲秒数，避免号主正在打字时分身抢焦点。"""
    try:
        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            tick = ctypes.windll.kernel32.GetTickCount()
            elapsed = (tick - lii.dwTime) & 0xFFFFFFFF
            return elapsed / 1000.0
    except Exception:
        pass
    return 999.0


def find_weixin_exe() -> str | None:
    for p in WEIXIN_DEFAULT_EXES:
        if os.path.isfile(p):
            return p
    return None


class WeChatTransport:
    """真实微信 4.x 收发器（读：SQLCipher4 本地库增量轮询；写：UIA 优先 / 坐标+OCR 兜底 + 数据库落库回读）。"""

    def __init__(self, cfg):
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

            try:
                from pypinyin import Style, lazy_pinyin
            except Exception:
                lazy_pinyin = None
                Style = None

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
            except Exception as e:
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
                        if not py_full and lazy_pinyin is not None:
                            try:
                                base_str = f"{remark} {nick}".strip()
                                py_full = "".join(lazy_pinyin(base_str)).lower()
                                py_init = "".join(lazy_pinyin(base_str, style=Style.FIRST_LETTER)).lower()
                            except Exception:
                                pass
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
                except Exception as e:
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
        except Exception:
            self._gui = None
        return False

    def ensure_wechat_awake(self) -> bool:
        """若微信未启动或在托盘，唤起 Weixin.exe 并绑定主窗（支持宽屏与竖屏 portrait 布局）。"""
        from wechatauto.guia import WeChatGUI

        if self.is_ready_to_send():
            return True

        try:
            self._gui = WeChatGUI()
            return True
        except Exception:
            pass

        exe = find_weixin_exe()
        if exe:
            log.info("未检测到可见微信主窗，尝试唤起 Weixin.exe: %s", exe)
            try:
                subprocess.Popen([exe], close_fds=True)
            except Exception as e:
                log.warning("启动 Weixin.exe 失败: %s", e)
            for _ in range(12):
                time.sleep(1.0)
                try:
                    self._gui = WeChatGUI()
                    return True
                except Exception:
                    continue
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

    def _session_watermark(self, wxid: str) -> tuple[int, set[tuple[int, int]]]:
        """记录目标会话当前顶部消息的身份集合，作为本次发送回读的门槛。"""
        try:
            rows = self.db.get_messages(wxid, limit=8) or []
        except Exception:
            return 0, set()
        if not rows:
            return 0, set()
        seq = max(int(r.get("sort_seq") or 0) for r in rows)
        ids = {(int(r.get("sort_seq") or 0), int(r.get("local_id") or 0)) for r in rows}
        return seq, ids

    def _verify_landed(self, wxid: str, text: str, watermark: tuple[int, set[tuple[int, int]]], timeout: float = 8.0) -> bool:
        """只在目标 wxid 的会话里回读，确认这条消息确实发给了正确的人。"""
        base_seq, seen_ids = watermark
        deadline = time.time() + timeout
        while True:
            try:
                rows = self.db.get_messages(wxid, limit=8) or []
            except Exception:
                rows = []
            for m in rows:
                seq = int(m.get("sort_seq") or 0)
                ident = (seq, int(m.get("local_id") or 0))
                if seq < base_seq or ident in seen_ids:
                    continue
                if m.get("sender_id") != 2:
                    continue
                if (m.get("content") or "") == text:
                    return True
            if time.time() >= deadline:
                return False
            time.sleep(0.6)

    def send_text(self, wxid: str, display_label: str, text: str) -> tuple[bool, str]:
        """向指定联系人发送一条文本，带剪贴板还原 + 按 wxid 精确回读确认。"""
        if "@chatroom" in wxid:
            return False, "禁止向群聊发送"
        with self._send_lock:
            if not self.ensure_wechat_awake() or self._gui is None:
                return False, "微信主窗口未就绪（可能未登录或锁屏）"
            self._wait_user_idle()
            watermark = self._session_watermark(wxid)
            saved_clip = None
            try:
                saved_clip = pyperclip.paste()
            except Exception:
                pass
            try:
                # 驱动界面打开会话必须传备注名/昵称（搜索框不认 wxid），因此这里关掉 vendor 的模糊回读
                resp = self._gui.send_msg(text, who=display_label, verify=False)
                if not resp.is_success:
                    return False, str(resp.get("message") or "发送未确认")
            except Exception as e:
                self._gui = None
                return False, f"发送异常: {e}"
            finally:
                if saved_clip is not None:
                    try:
                        pyperclip.copy(saved_clip)
                    except Exception:
                        pass
            if self._verify_landed(wxid, text, watermark):
                return True, "ok"
            return False, "发送器报告成功，但未在目标会话回读到该消息（疑似发错人或未落库），已停止后续动作"

    def send_image(self, wxid: str, display_label: str, image_path: Path) -> tuple[bool, str]:
        if "@chatroom" in wxid:
            return False, "禁止向群聊发图"
        with self._send_lock:
            if not self.ensure_wechat_awake() or self._gui is None:
                return False, "微信主窗口未就绪"
            self._wait_user_idle()
            try:
                resp = self._gui.send_image(str(image_path), who=display_label, verify=True)
                if resp.is_success:
                    return True, "图片已发送并确认"
                return False, str(resp.get("message") or "图片发送未确认")
            except Exception as e:
                self._gui = None
                return False, f"发图异常: {e}"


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
                item = dict(v)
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
