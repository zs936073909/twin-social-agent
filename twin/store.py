"""SQLite 状态存储 v2：联系人专属画像、主动配额、真实相册打标目录、主人画像与全局运行开关。

核心隔离原则：
1. messages 表查询强制绑定单个 wxid，绝不提供跨联系人的原始消息查询接口。
2. 军师横向比较只读取 contacts 表的结构化画像，不含任何人的聊天原文。
"""
from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .config import DATA, DB_FILE, FACTS_FILE

SECRET_FILE = DATA / ".secret_key"
_ENC_PREFIX = "enc:v1:"


def _master_key() -> bytes:
    """本机密钥：首次运行随机生成并持久化，仅用于加密本地库中的中转站 API Key。"""
    try:
        if SECRET_FILE.is_file():
            raw = SECRET_FILE.read_text(encoding="utf-8").strip()
            if raw:
                return base64.urlsafe_b64decode(raw)
    except Exception:
        pass
    key = hashlib.sha256(f"{SECRET_FILE}|{time.time_ns()}".encode("utf-8")).digest()
    try:
        SECRET_FILE.parent.mkdir(parents=True, exist_ok=True)
        SECRET_FILE.write_text(base64.urlsafe_b64encode(key).decode("ascii"), encoding="utf-8")
    except Exception:
        pass
    return key


def _fernet():
    from cryptography.fernet import Fernet

    return Fernet(base64.urlsafe_b64encode(_master_key()))


def encrypt_secret(plain: str) -> str:
    s = (plain or "").strip()
    if not s or s.startswith(_ENC_PREFIX):
        return s
    try:
        return _ENC_PREFIX + _fernet().encrypt(s.encode("utf-8")).decode("ascii")
    except Exception:
        return s


def decrypt_secret(stored: str) -> str:
    s = (stored or "").strip()
    if not s.startswith(_ENC_PREFIX):
        return s
    try:
        return _fernet().decrypt(s[len(_ENC_PREFIX):].encode("ascii")).decode("utf-8")
    except Exception:
        return ""

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS contacts (
    wxid TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    nickname TEXT DEFAULT '',
    tier TEXT DEFAULT 'keep',              -- push | keep | down | paused
    zone TEXT DEFAULT 'insufficient_evidence', -- mutual | insufficient_evidence | imbalanced | rejected
    mbti TEXT DEFAULT '',
    subjective_score TEXT DEFAULT '',
    background TEXT DEFAULT '',
    goal_expectation TEXT DEFAULT '自然日常相处，看互动反馈决定深浅',
    expectation_adopted INTEGER DEFAULT 1,
    persona_portrait TEXT DEFAULT '',      -- 她是什么样的人（基于聊天证据）
    chat_playbook TEXT DEFAULT '',         -- 针对她与预期的专属沟通打法
    allow_proactive INTEGER DEFAULT 1,     -- 1=允许按配额主动, 0=只被动回绝不主动
    weekly_proactive_max INTEGER DEFAULT 2,-- 每周最多主动次数
    when_to_proactive TEXT DEFAULT '晚间空闲且距上次互动超过1天时，用轻话题或生活切片单句轻触',
    when_not_proactive TEXT DEFAULT '我方发了最后一条对方尚未回复时、工作忙碌时段、对方刚冷淡敷衍后',
    photo_rule TEXT DEFAULT '仅在聊到美食/路途见闻或对方先晒日常图时偶发1张真实生活切片，不主动硬塞图',
    stage TEXT DEFAULT '日常接触',
    pursuit_stage TEXT DEFAULT 'icebreak',
    heat_score INTEGER DEFAULT 50,
    open_loops_json TEXT DEFAULT '[]',
    strategy_report_json TEXT DEFAULT '{}',
    preferences_json TEXT DEFAULT '[]',
    signals_json TEXT DEFAULT '[]',
    hypotheses_json TEXT DEFAULT '[]',
    assessment TEXT DEFAULT '',
    watermark_seq INTEGER DEFAULT 0,
    stopped INTEGER DEFAULT 0,
    takeover_until REAL DEFAULT 0,
    takeover_reason TEXT DEFAULT '',
    next_proactive_at REAL DEFAULT 0,
    unanswered_proactive INTEGER DEFAULT 0,
    last_inbound_at REAL DEFAULT 0,
    last_outbound_at REAL DEFAULT 0,
    inbound_total INTEGER DEFAULT 0,
    outbound_twin_total INTEGER DEFAULT 0,
    outbound_owner_total INTEGER DEFAULT 0,
    updated_at REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    wxid TEXT NOT NULL,
    local_id INTEGER DEFAULT 0,
    sort_seq INTEGER DEFAULT 0,
    direction TEXT NOT NULL,               -- in | out_twin | out_owner
    msg_type TEXT DEFAULT '文本',
    content TEXT NOT NULL,
    media_path TEXT DEFAULT '',
    is_history INTEGER DEFAULT 0,
    created_at REAL NOT NULL,
    UNIQUE(wxid, sort_seq, local_id, direction)
);
CREATE INDEX IF NOT EXISTS idx_messages_wxid_id ON messages(wxid, id);

CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger_type TEXT NOT NULL,
    target_wxid TEXT DEFAULT '',
    target_label TEXT DEFAULT '',
    inbound_msg_count INTEGER DEFAULT 0,
    model_used TEXT DEFAULT '',
    latency_ms INTEGER DEFAULT 0,
    decisions_count INTEGER DEFAULT 0,
    decision_items_json TEXT DEFAULT '[]',
    strategy TEXT DEFAULT '',
    raw_json TEXT DEFAULT '{}',
    escalated INTEGER DEFAULT 0,
    escalate_kind TEXT DEFAULT '',
    owner_intervened INTEGER DEFAULT 0,
    status TEXT DEFAULT 'ok',
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    wxid TEXT NOT NULL,
    label TEXT NOT NULL,
    kind TEXT NOT NULL,
    summary TEXT NOT NULL,
    trigger_messages TEXT DEFAULT '',
    draft_reply TEXT DEFAULT '',
    fact_question TEXT DEFAULT '',
    decision_id INTEGER DEFAULT 0,
    status TEXT DEFAULT 'open',
    resolution TEXT DEFAULT '',
    created_at REAL NOT NULL,
    resolved_at REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS photos_catalog (
    path TEXT PRIMARY KEY,
    filename TEXT NOT NULL,
    category TEXT DEFAULT 'food',          -- food | scenery | hobby | funny
    caption TEXT DEFAULT '',               -- 照片内容简述（供匹配聊天语境）
    time_fit TEXT DEFAULT 'any',           -- any | day | night
    source TEXT DEFAULT 'real',            -- real | ai_fill
    added_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS photo_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    photo_path TEXT NOT NULL,
    kind TEXT NOT NULL,
    wxid TEXT NOT NULL,
    scene_desc TEXT DEFAULT '',
    sent_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_timeline (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    slot TEXT NOT NULL,
    fact TEXT NOT NULL,
    source_wxid TEXT DEFAULT '',
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_providers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    preset TEXT DEFAULT 'custom',
    kind TEXT DEFAULT 'chat',              -- chat | image
    base_url TEXT NOT NULL,
    api_key TEXT DEFAULT '',
    model TEXT NOT NULL,
    priority INTEGER DEFAULT 10,           -- 越小越优先
    weight INTEGER DEFAULT 1,
    enabled INTEGER DEFAULT 1,
    status TEXT DEFAULT 'untested',        -- untested | healthy | degraded | unhealthy | cooldown
    json_ok INTEGER DEFAULT 0,
    last_latency_ms INTEGER DEFAULT 0,
    last_error TEXT DEFAULT '',
    last_checked_at REAL DEFAULT 0,
    cooldown_until REAL DEFAULT 0,
    consecutive_fails INTEGER DEFAULT 0,
    success_count INTEGER DEFAULT 0,
    fail_count INTEGER DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS kv (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    provider_id INTEGER DEFAULT 0,
    provider_name TEXT DEFAULT '',
    model TEXT DEFAULT '',
    prompt_tokens INTEGER DEFAULT 0,
    completion_tokens INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_llm_usage_ts ON llm_usage(ts);
"""

MIGRATE_CONTACT_COLS = {
    "goal_expectation": "TEXT DEFAULT '自然日常相处，看互动反馈决定深浅'",
    "expectation_adopted": "INTEGER DEFAULT 1",
    "persona_portrait": "TEXT DEFAULT ''",
    "chat_playbook": "TEXT DEFAULT ''",
    "allow_proactive": "INTEGER DEFAULT 1",
    "weekly_proactive_max": "INTEGER DEFAULT 2",
    "when_to_proactive": "TEXT DEFAULT '晚间空闲且距上次互动超过1天时，用轻话题单句轻触'",
    "when_not_proactive": "TEXT DEFAULT '我方发了最后一条对方尚未回复时、工作忙碌时段'",
    "photo_rule": "TEXT DEFAULT '仅在聊到美食/路途见闻或对方先晒图时偶发1张真实切片'",
    "pursuit_stage": "TEXT DEFAULT 'icebreak'",
    "heat_score": "INTEGER DEFAULT 50",
    "open_loops_json": "TEXT DEFAULT '[]'",
    "strategy_report_json": "TEXT DEFAULT '{}'",
}


class Store:
    def __init__(self, db_path: Path | None = None, facts_path: Path | None = None):
        self.db_path = Path(db_path or DB_FILE)
        self.facts_path = Path(facts_path or FACTS_FILE)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._seq_gen = int(time.time() * 1000)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._migrate()
            # 初始化默认开关：自动值守默认开，关掉页面同时退出后台默认开
            self._conn.execute("INSERT OR IGNORE INTO kv(k,v) VALUES('auto_enabled','0')")
            self._conn.execute("INSERT OR IGNORE INTO kv(k,v) VALUES('exit_on_window_close','1')")
            self._conn.execute("INSERT OR IGNORE INTO kv(k,v) VALUES('llm_routing_strategy','priority')")
            self._conn.execute("INSERT OR IGNORE INTO kv(k,v) VALUES('llm_auto_probe_failed','1')")
            self._conn.commit()

    def _migrate(self) -> None:
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(contacts)").fetchall()}
        for col, ddl in MIGRATE_CONTACT_COLS.items():
            if col not in cols:
                self._conn.execute(f"ALTER TABLE contacts ADD COLUMN {col} {ddl}")
        mcols = {r["name"] for r in self._conn.execute("PRAGMA table_info(messages)").fetchall()}
        if "is_history" not in mcols:
            self._conn.execute("ALTER TABLE messages ADD COLUMN is_history INTEGER DEFAULT 0")
        pcols = {r["name"] for r in self._conn.execute("PRAGMA table_info(photos_catalog)").fetchall()}
        if "source" not in pcols:
            self._conn.execute("ALTER TABLE photos_catalog ADD COLUMN source TEXT DEFAULT 'real'")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------------- 全局开关与主人画像 ----------------
    def get_kv(self, k: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
            return row["v"] if row else default

    def set_kv(self, k: str, v: str) -> None:
        with self._lock:
            self._conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES(?,?)", (k, str(v)))
            self._conn.commit()

    @property
    def auto_enabled(self) -> bool:
        return self.get_kv("auto_enabled", "0") == "1"

    @property
    def mode(self) -> str:
        """两种严格分离的运行模式：confirm=只出草稿等本人确认；auto=自主发送且从不向本人确认。"""
        return "auto" if self.auto_enabled else "confirm"

    @property
    def exit_on_window_close(self) -> bool:
        return self.get_kv("exit_on_window_close", "1") == "1"

    def get_owner_profile(self) -> dict[str, Any]:
        raw = self.get_kv("owner_profile_json", "")
        default = {
            "nickname": "阿泽",
            "occupation": "",
            "city": "",
            "personality": "说话简短直接、爱开点冷幽默玩笑、不油腻不讨好",
            "hobbies": "",
            "schedule": "工作日白天忙正事，午休和晚上较空；凌晨1点后睡",
            "boundaries": "不虚构经历，涉及线下邀约见面或确认关系必须由我本人拍板",
        }
        if not raw:
            return default
        try:
            d = json.loads(raw)
            default.update(d)
            return default
        except Exception:
            return default

    def save_owner_profile(self, data: dict[str, Any]) -> dict[str, Any]:
        cur = self.get_owner_profile()
        for k in ("nickname", "occupation", "city", "personality", "hobbies", "schedule", "boundaries"):
            if k in data and data[k] is not None:
                cur[k] = str(data[k]).strip()
        self.set_kv("owner_profile_json", json.dumps(cur, ensure_ascii=False))
        if cur.get("nickname") and cur.get("personality") and (cur.get("occupation") or cur.get("city") or cur.get("hobbies")):
            self.set_kv("persona_submitted", "1")
        return cur

    def get_photo_policy(self) -> dict[str, Any]:
        raw = self.get_kv("photo_policy_json", "")
        default = {
            "allow_on_demand_ai": True,
            "configured": False,
            "food_pref": "家常面食、街边小店简餐、冰美式咖啡",
            "scene_pref": "傍晚下班街角晚霞、绿树步道、雨天车窗",
            "vibe_pref": "手机第一视角随手拍自然光，无滤镜生活烟火气",
        }
        if not raw:
            return default
        try:
            default.update(json.loads(raw))
        except Exception:
            pass
        return default

    def save_photo_policy(self, data: dict[str, Any]) -> dict[str, Any]:
        cur = self.get_photo_policy()
        if "allow_on_demand_ai" in data:
            cur["allow_on_demand_ai"] = bool(data["allow_on_demand_ai"])
        for k in ("food_pref", "scene_pref", "vibe_pref"):
            if k in data and data[k] is not None:
                cur[k] = str(data[k]).strip()
        cur["configured"] = True
        self.set_kv("photo_policy_json", json.dumps(cur, ensure_ascii=False))
        return cur

    def get_readiness(self, min_photos: int = 1, require_llm: bool = True) -> dict[str, Any]:
        """硬性准入检查：
        方案 A (require_llm=True)：
          1. 至少有 1 个对话模型渠道通过「真连通检测」（或近期实聊成功）；
          2. 必须填写并保存「我的人格画像」；
          3. 必须提交至少 1 张真实标注照片，或者配置好「聊天时按需即时 AI 生图偏好」（不提前预生冗余图）。
        方案 B (require_llm=False)：直接使用宿主 Agent 模型，不要求配置 Twin 内部模型池。
        """
        prof = self.get_owner_profile()
        submitted = self.get_kv("persona_submitted", "0") == "1"
        persona_ok = bool(
            submitted
            and prof.get("nickname", "").strip()
            and prof.get("personality", "").strip()
            and (prof.get("city", "").strip() or prof.get("occupation", "").strip())
            and prof.get("hobbies", "").strip()
        )
        photos = self.list_real_catalog()
        photo_count = len(photos)
        real_count = sum(1 for p in photos if p.get("source", "real") == "real")
        ai_count = photo_count - real_count
        pp = self.get_photo_policy()
        on_demand_ok = bool(pp.get("configured") and pp.get("allow_on_demand_ai") and (pp.get("food_pref") or pp.get("scene_pref")))
        photos_ok = (real_count >= min_photos) or on_demand_ok

        pool = self.llm_pool_summary()
        llm_ok = (not require_llm) or (pool["healthy_chat"] >= 1)

        missing: list[str] = []
        if require_llm and not llm_ok:
            if pool["enabled_chat"] == 0:
                missing.append("在「模型与中转站」至少接入 1 个对话模型并完成真连通检测")
            elif pool["untested_chat"] > 0 and pool["unhealthy_chat"] == 0:
                missing.append("在「模型与中转站」点击一键真连通检测，确认模型已真正接通")
            else:
                missing.append("当前启用的对话模型均未连通，请更换 Key / 补充备用中转站并通过检测")
        if not persona_ok:
            missing.append("完成「我的人格画像」填写并保存（称呼、城市/职业、性格底色、日常兴趣必填）")
        if not photos_ok:
            missing.append("提交至少 1 张你本人的真实生活照片（逐张标明内容），或保存「聊天即时按需 AI 补图偏好」")
        return {
            "ready": bool(llm_ok and persona_ok and photos_ok),
            "llm_ready": llm_ok,
            "llm_healthy_count": pool["healthy_chat"],
            "llm_enabled_count": pool["enabled_chat"],
            "llm_untested_count": pool["untested_chat"],
            "persona_ready": persona_ok,
            "photos_ready": photos_ok,
            "photo_count": photo_count,
            "real_photo_count": real_count,
            "ai_photo_count": ai_count,
            "on_demand_ai_ready": on_demand_ok,
            "min_photos": min_photos,
            "deficit": 0 if photos_ok else max(0, min_photos - real_count),
            "missing": missing,
        }

    # ---------------- 多供应商 / 中转站渠道池与熔断健康状态 ----------------
    @staticmethod
    def _mask_secret(key: str) -> str:
        s = (key or "").strip()
        if not s:
            return ""
        if len(s) <= 8:
            return s[:2] + "****"
        return s[:4] + "****" + s[-4:]

    def get_llm_routing_config(self) -> dict[str, Any]:
        strategy = self.get_kv("llm_routing_strategy", "priority")
        if strategy not in ("priority", "round_robin", "fastest"):
            strategy = "priority"
        return {
            "strategy": strategy,
            "auto_probe_failed": self.get_kv("llm_auto_probe_failed", "1") == "1",
        }

    def save_llm_routing_config(self, data: dict[str, Any]) -> dict[str, Any]:
        st = str(data.get("strategy") or "").strip()
        if st in ("priority", "round_robin", "fastest"):
            self.set_kv("llm_routing_strategy", st)
        if "auto_probe_failed" in data:
            self.set_kv("llm_auto_probe_failed", "1" if data["auto_probe_failed"] else "0")
        return self.get_llm_routing_config()

    def list_llm_providers(self, kind: str | None = None, mask_key: bool = False) -> list[dict[str, Any]]:
        now = time.time()
        with self._lock:
            if kind:
                rows = self._conn.execute(
                    "SELECT * FROM llm_providers WHERE kind=? ORDER BY priority ASC, id ASC", (kind,)
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM llm_providers ORDER BY kind ASC, priority ASC, id ASC"
                ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["enabled"] = bool(d.get("enabled", 1))
            d["json_ok"] = bool(d.get("json_ok", 0))
            cd_rem = max(0, int(float(d.get("cooldown_until") or 0) - now))
            d["cooldown_remaining_s"] = cd_rem
            if d["status"] == "cooldown" and cd_rem == 0:
                d["status"] = "degraded"
            raw_k = decrypt_secret(str(d.get("api_key") or ""))
            d["has_api_key"] = bool(raw_k)
            d["api_key_masked"] = self._mask_secret(raw_k)
            if mask_key:
                d.pop("api_key", None)
            else:
                d["api_key"] = raw_k
            out.append(d)
        return out

    def get_llm_provider(self, pid: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM llm_providers WHERE id=?", (int(pid),)).fetchone()
            if not row:
                return None
            d = dict(row)
            d["enabled"] = bool(d.get("enabled", 1))
            d["json_ok"] = bool(d.get("json_ok", 0))
            plain_key = decrypt_secret(str(d.get("api_key") or ""))
            d["api_key"] = plain_key
            d["has_api_key"] = bool(plain_key)
            d["api_key_masked"] = self._mask_secret(plain_key)
            return d

    def save_llm_provider(self, data: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        pid = data.get("id")
        name = str(data.get("name") or "").strip()
        preset = str(data.get("preset") or "custom").strip()
        kind = "image" if str(data.get("kind") or "chat").strip() == "image" else "chat"
        base_url = str(data.get("base_url") or "").strip().rstrip("/")
        model = str(data.get("model") or "").strip()
        raw_key = str(data.get("api_key") or "").strip()
        enabled = 1 if data.get("enabled", True) else 0
        weight = max(1, min(100, int(data.get("weight") or 1)))
        if not name:
            name = f"{preset} · {model[:24]}" if model else "自定义渠道"

        with self._lock:
            if pid:
                existing = self._conn.execute("SELECT * FROM llm_providers WHERE id=?", (int(pid),)).fetchone()
                if not existing:
                    raise ValueError(f"provider id={pid} not found")
                # 留空或传掩码占位时沿用原 Key
                existing_key = decrypt_secret(str(existing["api_key"] or ""))
                final_key = existing_key if (not raw_key or "****" in raw_key) else raw_key
                prio = int(data["priority"]) if data.get("priority") is not None else int(existing["priority"])
                changed_conn = (
                    base_url != str(existing["base_url"])
                    or model != str(existing["model"])
                    or final_key != existing_key
                )
                if changed_conn:
                    self._conn.execute(
                        """UPDATE llm_providers SET
                            name=?, preset=?, kind=?, base_url=?, api_key=?, model=?,
                            priority=?, weight=?, enabled=?, status='untested', json_ok=0,
                            last_error='', cooldown_until=0, consecutive_fails=0, updated_at=?
                           WHERE id=?""",
                        (name, preset, kind, base_url, encrypt_secret(final_key), model, prio, weight, enabled, now, int(pid)),
                    )
                else:
                    self._conn.execute(
                        """UPDATE llm_providers SET
                            name=?, preset=?, kind=?, priority=?, weight=?, enabled=?, updated_at=?
                           WHERE id=?""",
                        (name, preset, kind, prio, weight, enabled, now, int(pid)),
                    )
                self._conn.commit()
                return self.get_llm_provider(int(pid))  # type: ignore
            else:
                if data.get("priority") is not None:
                    prio = int(data["priority"])
                else:
                    row = self._conn.execute(
                        "SELECT COALESCE(MAX(priority), 0) FROM llm_providers WHERE kind=?", (kind,)
                    ).fetchone()
                    prio = int(row[0]) + 10
                cur = self._conn.execute(
                    """INSERT INTO llm_providers(
                        name, preset, kind, base_url, api_key, model, priority, weight, enabled,
                        status, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?, 'untested', ?, ?)""",
                    (name, preset, kind, base_url, encrypt_secret(raw_key), model, prio, weight, enabled, now, now),
                )
                self._conn.commit()
                return self.get_llm_provider(int(cur.lastrowid))  # type: ignore

    def record_llm_usage(
        self,
        provider_id: int,
        provider_name: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT INTO llm_usage(ts, provider_id, provider_name, model, prompt_tokens, completion_tokens)
                   VALUES(?,?,?,?,?,?)""",
                (time.time(), int(provider_id), str(provider_name), str(model),
                 max(0, int(prompt_tokens)), max(0, int(completion_tokens))),
            )
            self._conn.commit()

    def llm_usage_summary(self, days: int = 1) -> dict[str, Any]:
        since = time.time() - max(1, int(days)) * 86400
        with self._lock:
            rows = self._conn.execute(
                """SELECT provider_name, model, COUNT(*) n,
                          SUM(prompt_tokens) p, SUM(completion_tokens) c
                     FROM llm_usage WHERE ts >= ?
                    GROUP BY provider_name, model ORDER BY (p + c) DESC""",
                (since,),
            ).fetchall()
        items = [
            {
                "provider": r["provider_name"],
                "model": r["model"],
                "calls": int(r["n"]),
                "prompt_tokens": int(r["p"] or 0),
                "completion_tokens": int(r["c"] or 0),
                "total_tokens": int((r["p"] or 0) + (r["c"] or 0)),
            }
            for r in rows
        ]
        return {
            "days": days,
            "calls": sum(i["calls"] for i in items),
            "prompt_tokens": sum(i["prompt_tokens"] for i in items),
            "completion_tokens": sum(i["completion_tokens"] for i in items),
            "total_tokens": sum(i["total_tokens"] for i in items),
            "by_channel": items,
        }

    def delete_llm_provider(self, pid: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM llm_providers WHERE id=?", (int(pid),))
            self._conn.commit()

    def batch_save_llm_providers(self, base_data: dict[str, Any], models: list[str]) -> list[dict[str, Any]]:
        """同一供应商/中转站一次勾选多个模型批量入池（免重复填写 Base URL 与 API Key），自动去重。"""
        base_url = str(base_data.get("base_url") or "").strip().rstrip("/")
        api_key = str(base_data.get("api_key") or "").strip()
        preset = str(base_data.get("preset") or "custom").strip()
        kind = "image" if str(base_data.get("kind") or "chat").strip() == "image" else "chat"
        prefix = str(base_data.get("name_prefix") or base_data.get("name") or preset).strip()
        weight = max(1, min(100, int(base_data.get("weight") or 1)))
        enabled = bool(base_data.get("enabled", True))

        existing_map = {
            (str(p["base_url"]).rstrip("/"), str(p["model"]), str(p["kind"])): p
            for p in self.list_llm_providers(kind=kind, mask_key=False)
        }
        saved: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw_m in models:
            m = str(raw_m or "").strip()
            if not m or m in seen:
                continue
            seen.add(m)
            short_m = m.split("/")[-1][:26]
            ex = existing_map.get((base_url, m, kind))
            payload = {
                "id": ex["id"] if ex else None,
                "name": ex["name"] if ex else f"{prefix} · {short_m}",
                "preset": preset,
                "kind": kind,
                "base_url": base_url,
                "api_key": api_key,
                "model": m,
                "weight": weight,
                "enabled": enabled,
            }
            saved.append(self.save_llm_provider(payload))
        return saved

    def reorder_llm_providers(self, ordered_ids: list[int]) -> None:
        now = time.time()
        with self._lock:
            for idx, pid in enumerate(ordered_ids, start=1):
                self._conn.execute(
                    "UPDATE llm_providers SET priority=?, updated_at=? WHERE id=?",
                    (idx * 10, now, int(pid)),
                )
            self._conn.commit()

    def record_provider_probe(
        self,
        pid: int,
        ok: bool,
        status: str,
        latency_ms: int,
        error: str = "",
        json_ok: bool = False,
        cooldown_seconds: float = 0.0,
    ) -> None:
        now = time.time()
        cd_until = (now + cooldown_seconds) if (not ok and cooldown_seconds > 0) else 0.0
        with self._lock:
            if ok:
                self._conn.execute(
                    """UPDATE llm_providers SET
                        status=?, json_ok=?, last_latency_ms=?, last_error='',
                        last_checked_at=?, cooldown_until=0, consecutive_fails=0, updated_at=?
                       WHERE id=?""",
                    (status, 1 if json_ok else 0, int(latency_ms), now, now, int(pid)),
                )
            else:
                self._conn.execute(
                    """UPDATE llm_providers SET
                        status=?, json_ok=0, last_latency_ms=?, last_error=?,
                        last_checked_at=?, cooldown_until=?, consecutive_fails=consecutive_fails+1, updated_at=?
                       WHERE id=?""",
                    (status, int(latency_ms), str(error)[:240], now, cd_until, now, int(pid)),
                )
            self._conn.commit()

    def record_provider_call_result(
        self,
        pid: int,
        ok: bool,
        latency_ms: int,
        error: str = "",
        cooldown_seconds: float = 0.0,
        status: str = "",
        json_ok: bool = True,
    ) -> None:
        now = time.time()
        with self._lock:
            if ok:
                self._conn.execute(
                    """UPDATE llm_providers SET
                        status='healthy', json_ok=?, last_latency_ms=?, last_error='',
                        last_checked_at=?, cooldown_until=0, consecutive_fails=0,
                        success_count=success_count+1, updated_at=?
                       WHERE id=?""",
                    (1 if json_ok else 0, int(latency_ms), now, now, int(pid)),
                )
            else:
                st = status or ("cooldown" if cooldown_seconds > 0 else "unhealthy")
                cd_until = (now + cooldown_seconds) if cooldown_seconds > 0 else 0.0
                self._conn.execute(
                    """UPDATE llm_providers SET
                        status=?, last_latency_ms=?, last_error=?, last_checked_at=?,
                        cooldown_until=?, consecutive_fails=consecutive_fails+1,
                        fail_count=fail_count+1, updated_at=?
                       WHERE id=?""",
                    (st, int(latency_ms), str(error)[:240], now, cd_until, now, int(pid)),
                )
            self._conn.commit()

    def seed_default_providers_from_config(self, cfg) -> int:
        """首次启动将 config.toml + .env 中的现有配置自动迁移为默认渠道（零手动重配）。"""
        with self._lock:
            cnt = int(self._conn.execute("SELECT COUNT(*) FROM llm_providers").fetchone()[0])
            if cnt > 0:
                return 0
        api_key = getattr(cfg, "api_key", "") or ""
        base_url = str(cfg.get("llm", "base_url", "https://api-inference.modelscope.cn/v1")).rstrip("/")
        primary = str(cfg.get("llm", "model", "Qwen/Qwen3.8-Flash-Next")).strip()
        fallbacks = list(cfg.get("llm", "fallback_models", []))
        preset = "modelscope" if "modelscope.cn" in base_url else "custom"
        created = 0
        if primary:
            self.save_llm_provider({
                "name": f"默认主模型 · {primary.split('/')[-1]}",
                "preset": preset,
                "kind": "chat",
                "base_url": base_url,
                "api_key": api_key,
                "model": primary,
                "priority": 10,
                "enabled": bool(api_key),
            })
            created += 1
        prio = 20
        for fb in fallbacks:
            fb = str(fb or "").strip()
            if not fb or fb == primary:
                continue
            # 魔搭上未绑定的 Zhipu 模型默认禁用避免干扰首次探活，用户绑定后可一键开启
            auto_en = bool(api_key) and not ("modelscope.cn" in base_url and fb.startswith("ZhipuAI/"))
            self.save_llm_provider({
                "name": f"备用模型 · {fb.split('/')[-1]}",
                "preset": preset,
                "kind": "chat",
                "base_url": base_url,
                "api_key": api_key,
                "model": fb,
                "priority": prio,
                "enabled": auto_en,
            })
            prio += 10
            created += 1
        img_model = str(cfg.get("image", "model", "Qwen/Qwen-Image")).strip()
        if img_model:
            self.save_llm_provider({
                "name": f"即时生图 · {img_model.split('/')[-1]}",
                "preset": preset,
                "kind": "image",
                "base_url": base_url,
                "api_key": api_key,
                "model": img_model,
                "priority": 10,
                "enabled": bool(api_key),
            })
            created += 1
        return created

    def llm_pool_summary(self) -> dict[str, Any]:
        chats = self.list_llm_providers(kind="chat", mask_key=True)
        imgs = self.list_llm_providers(kind="image", mask_key=True)
        en_chat = [p for p in chats if p["enabled"]]
        healthy = [p for p in en_chat if p["status"] in ("healthy", "degraded") and p["cooldown_remaining_s"] == 0]
        cooldown = [p for p in en_chat if p["cooldown_remaining_s"] > 0]
        untested = [p for p in en_chat if p["status"] == "untested"]
        unhealthy = [p for p in en_chat if p["status"] == "unhealthy"]
        primary = healthy[0] if healthy else (en_chat[0] if en_chat else None)
        return {
            "total_chat": len(chats),
            "enabled_chat": len(en_chat),
            "healthy_chat": len(healthy),
            "cooldown_chat": len(cooldown),
            "untested_chat": len(untested),
            "unhealthy_chat": len(unhealthy),
            "enabled_image": sum(1 for p in imgs if p["enabled"]),
            "primary_name": primary["name"] if primary else "",
            "primary_latency_ms": primary["last_latency_ms"] if primary else 0,
            "routing": self.get_llm_routing_config(),
        }

    # ---------------- 事实库 ----------------
    def read_facts(self) -> list[str]:
        if not self.facts_path.exists():
            return []
        out = []
        for line in self.facts_path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            out.append(s.lstrip("- ").strip())
        return out

    def append_fact(self, fact: str) -> None:
        fact = fact.strip().lstrip("- ").strip()
        if not fact:
            return
        if fact in self.read_facts():
            return
        with self._lock:
            prefix = ""
            if self.facts_path.exists():
                raw = self.facts_path.read_text(encoding="utf-8")
                if raw and not raw.endswith("\n"):
                    prefix = "\n"
            else:
                self.facts_path.parent.mkdir(parents=True, exist_ok=True)
                self.facts_path.write_text("# 我的事实库\n\n", encoding="utf-8")
            with self.facts_path.open("a", encoding="utf-8") as f:
                f.write(f"{prefix}- {fact}\n")

    def delete_fact(self, fact: str) -> None:
        target = fact.strip()
        lines = self.read_facts()
        kept = [x for x in lines if x != target]
        with self._lock:
            body = "# 我的事实库\n\n" + "".join(f"- {x}\n" for x in kept)
            self.facts_path.write_text(body, encoding="utf-8")

    # ---------------- 今日时间线 ----------------
    def get_today_timeline(self, day: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT slot, fact FROM daily_timeline WHERE day=? ORDER BY id ASC", (day,)
            ).fetchall()
            return [dict(r) for r in rows]

    def add_today_anchor(self, day: str, slot: str, fact: str, source_wxid: str = "") -> None:
        fact = (fact or "").strip()
        if not fact:
            return
        with self._lock:
            exists = self._conn.execute(
                "SELECT 1 FROM daily_timeline WHERE day=? AND fact=?", (day, fact)
            ).fetchone()
            if not exists:
                self._conn.execute(
                    "INSERT INTO daily_timeline(day,slot,fact,source_wxid,created_at) VALUES(?,?,?,?,?)",
                    (day, slot or "today", fact, source_wxid, time.time()),
                )
                self._conn.commit()

    # ---------------- 联系人档案与动态增删改 ----------------
    def upsert_whitelist_contact(
        self,
        wxid: str,
        label: str,
        nickname: str = "",
        background: str = "",
        goal_expectation: str = "",
        mbti: str = "",
        subjective_score: str = "",
        initial_watermark: int = 0,
    ) -> dict:
        now = time.time()
        with self._lock:
            row = self._conn.execute("SELECT * FROM contacts WHERE wxid=?", (wxid,)).fetchone()
            if row is None:
                self._conn.execute(
                    """INSERT INTO contacts(
                        wxid,label,nickname,background,goal_expectation,mbti,subjective_score,
                        watermark_seq,next_proactive_at,updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (
                        wxid,
                        label,
                        nickname,
                        background,
                        goal_expectation or "自然日常相处，看互动反馈决定深浅",
                        mbti,
                        str(subjective_score or ""),
                        initial_watermark,
                        now + 24 * 3600,
                        now,
                    ),
                )
            else:
                self._conn.execute(
                    """UPDATE contacts SET
                        label=?,
                        nickname=CASE WHEN ? != '' THEN ? ELSE nickname END,
                        background=CASE WHEN ? != '' THEN ? ELSE background END,
                        goal_expectation=CASE WHEN ? != '' THEN ? ELSE goal_expectation END,
                        mbti=CASE WHEN ? != '' THEN ? ELSE mbti END,
                        subjective_score=CASE WHEN ? != '' THEN ? ELSE subjective_score END,
                        updated_at=?
                       WHERE wxid=?""",
                    (
                        label,
                        nickname, nickname,
                        background, background,
                        goal_expectation, goal_expectation,
                        mbti, mbti,
                        str(subjective_score or ""), str(subjective_score or ""),
                        now,
                        wxid,
                    ),
                )
            self._conn.commit()
            return self.get_contact(wxid)  # type: ignore

    def update_contact_dossier(self, wxid: str, fields: dict[str, Any]) -> dict | None:
        allowed = {
            "background", "goal_expectation", "expectation_adopted", "persona_portrait", "chat_playbook",
            "allow_proactive", "weekly_proactive_max", "when_to_proactive",
            "when_not_proactive", "photo_rule", "mbti", "subjective_score",
            "stage", "pursuit_stage", "heat_score", "assessment", "zone", "tier",
        }
        sets, vals = [], []
        for k, v in fields.items():
            if k in allowed and v is not None:
                sets.append(f"{k}=?")
                if k in ("allow_proactive", "weekly_proactive_max", "expectation_adopted", "heat_score"):
                    vals.append(int(v))
                else:
                    vals.append(str(v).strip())
        if "preferences" in fields and isinstance(fields["preferences"], list):
            sets.append("preferences_json=?")
            vals.append(json.dumps([str(x).strip() for x in fields["preferences"] if str(x).strip()], ensure_ascii=False))
        if "open_loops" in fields and isinstance(fields["open_loops"], list):
            sets.append("open_loops_json=?")
            vals.append(json.dumps(fields["open_loops"][-10:], ensure_ascii=False))
        if "strategy_report" in fields and isinstance(fields["strategy_report"], dict):
            sets.append("strategy_report_json=?")
            vals.append(json.dumps(fields["strategy_report"], ensure_ascii=False))
        if not sets:
            return self.get_contact(wxid)
        sets.append("updated_at=?")
        vals.append(time.time())
        vals.append(wxid)
        with self._lock:
            self._conn.execute(f"UPDATE contacts SET {', '.join(sets)} WHERE wxid=?", tuple(vals))
            self._conn.commit()
        return self.get_contact(wxid)

    def remove_contact(self, wxid: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM contacts WHERE wxid=?", (wxid,))
            self._conn.execute("DELETE FROM alerts WHERE wxid=? AND status='open'", (wxid,))
            self._conn.commit()

    def get_contact(self, wxid: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM contacts WHERE wxid=?", (wxid,)).fetchone()
            return self._unpack_contact(row) if row else None

    def list_contacts(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM contacts ORDER BY updated_at DESC").fetchall()
            return [self._unpack_contact(r) for r in rows]

    def _unpack_contact(self, row: sqlite3.Row) -> dict:
        d = dict(row)
        for k in ("preferences_json", "signals_json", "hypotheses_json", "open_loops_json"):
            try:
                d[k[:-5]] = json.loads(d.get(k) or "[]")
            except Exception:
                d[k[:-5]] = []
        try:
            d["strategy_report"] = json.loads(d.get("strategy_report_json") or "{}")
        except Exception:
            d["strategy_report"] = {}
        d["proactive_sent_7d"] = self.proactive_count_last_7d(d["wxid"])
        return d

    # ---------------- 全局战略分析报告 & Agent 实时热整改指令 ----------------
    def get_global_strategy_report(self) -> dict[str, Any]:
        raw = self.get_kv("global_strategy_json", "")
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except Exception:
            return {}

    def save_global_strategy_report(self, report: dict[str, Any]) -> dict[str, Any]:
        rep = dict(report)
        rep["updated_at"] = time.time()
        self.set_kv("global_strategy_json", json.dumps(rep, ensure_ascii=False))
        return rep

    def get_live_tuning(self) -> dict[str, Any]:
        raw = self.get_kv("live_tuning_json", "")
        default: dict[str, Any] = {
            "custom_directives": "",
            "debounce_min": None,
            "debounce_max": None,
            "quiet_start": "",
            "quiet_end": "",
            "max_daily_proactive_global": None,
            "updated_by": "",
            "updated_at": 0,
            "history": [],
        }
        if not raw:
            return default
        try:
            default.update(json.loads(raw))
        except Exception:
            pass
        return default

    def save_live_tuning(self, patch: dict[str, Any], actor: str = "owner", note: str = "") -> dict[str, Any]:
        cur = self.get_live_tuning()
        changes: list[str] = []
        if "custom_directives" in patch and patch["custom_directives"] is not None:
            cur["custom_directives"] = str(patch["custom_directives"]).strip()
            changes.append("全局个性化指令")
        for num_k in ("debounce_min", "debounce_max", "max_daily_proactive_global"):
            if num_k in patch:
                v = patch[num_k]
                cur[num_k] = int(v) if (v is not None and str(v).strip() != "") else None
                changes.append(num_k)
        for str_k in ("quiet_start", "quiet_end"):
            if str_k in patch and patch[str_k] is not None:
                cur[str_k] = str(patch[str_k]).strip()
                changes.append(str_k)
        cur["updated_by"] = actor
        cur["updated_at"] = time.time()
        hist = list(cur.get("history") or [])
        hist.append({
            "ts": time.strftime("%m-%d %H:%M"),
            "actor": actor,
            "note": note or ("更新：" + "、".join(changes) if changes else "实时调优"),
        })
        cur["history"] = hist[-20:]
        self.set_kv("live_tuning_json", json.dumps(cur, ensure_ascii=False))
        return cur

    def proactive_count_today_global(self) -> int:
        day_start = time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1))
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM decisions WHERE trigger_type='proactive' AND status='ok' AND created_at>=?",
                (day_start,),
            ).fetchone()
            return int(row[0]) if row else 0

    def proactive_count_last_7d(self, wxid: str) -> int:
        since = time.time() - 7 * 86400
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM decisions WHERE target_wxid=? AND trigger_type='proactive' AND status='ok' AND created_at>=?",
                (wxid, since),
            ).fetchone()
            return int(row[0]) if row else 0

    def update_watermark(self, wxid: str, seq: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE contacts SET watermark_seq=MAX(watermark_seq, ?), updated_at=? WHERE wxid=?",
                (int(seq), time.time(), wxid),
            )
            self._conn.commit()

    def set_takeover(self, wxid: str, hours: float, reason: str) -> None:
        until = (time.time() + hours * 3600) if hours > 0 else 0.0
        with self._lock:
            self._conn.execute(
                "UPDATE contacts SET takeover_until=?, takeover_reason=?, updated_at=? WHERE wxid=?",
                (until, reason if hours > 0 else "", time.time(), wxid),
            )
            self._conn.commit()

    def mark_stopped(self, wxid: str, stopped: bool, reason: str = "") -> None:
        with self._lock:
            if stopped:
                self._conn.execute(
                    "UPDATE contacts SET stopped=1, tier='paused', zone='rejected', takeover_reason=?, updated_at=? WHERE wxid=?",
                    (reason or "对方拒绝或冷淡，已自动停止", time.time(), wxid),
                )
            else:
                self._conn.execute(
                    "UPDATE contacts SET stopped=0, tier='keep', takeover_reason='', updated_at=? WHERE wxid=?",
                    (time.time(), wxid),
                )
            self._conn.commit()

    def apply_profile_patch(
        self,
        wxid: str,
        patch: dict[str, Any],
        new_signals: list[dict] | None = None,
        zone: str | None = None,
        tier: str | None = None,
        next_proactive_at: float | None = None,
    ) -> list[str]:
        changed: list[str] = []
        with self._lock:
            c = self.get_contact(wxid)
            if not c:
                return changed
            prefs = list(c["preferences"])
            for p in patch.get("add_preferences") or []:
                p = str(p).strip()
                if p and p not in prefs:
                    prefs.append(p)
                    changed.append(f"偏好+{p[:18]}")
            prefs = prefs[-60:]

            hyps = list(c["hypotheses"])
            for h in patch.get("hypotheses") or []:
                if isinstance(h, dict) and h.get("claim"):
                    hyps = [x for x in hyps if x.get("claim") != h["claim"]]
                    hyps.append({
                        "claim": str(h["claim"])[:120],
                        "confidence": str(h.get("confidence", "low")),
                        "evidence": str(h.get("evidence", ""))[:120],
                    })
                    changed.append("更新假设")
            hyps = hyps[-5:]

            sigs = list(c["signals"])
            for s in new_signals or []:
                if isinstance(s, dict) and s.get("summary"):
                    sigs.append({
                        "ts": time.strftime("%m-%d %H:%M"),
                        "polarity": str(s.get("polarity", "neutral")),
                        "summary": str(s["summary"])[:120],
                        "evidence": str(s.get("evidence", ""))[:80],
                    })
                    changed.append(f"信号:{s.get('polarity','neutral')}")
            sigs = sigs[-20:]

            stage = str(patch.get("stage") or c["stage"]).strip()
            assessment = str(patch.get("assessment") or c["assessment"]).strip()
            portrait = str(patch.get("persona_portrait") or c.get("persona_portrait") or "").strip()

            new_zone = zone if zone in ("mutual", "insufficient_evidence", "imbalanced", "rejected") else c["zone"]
            new_tier = tier if tier in ("push", "keep", "down", "paused") else c["tier"]
            if c["stopped"]:
                new_tier = "paused"
                new_zone = "rejected"

            p_stage = str(patch.get("pursuit_stage") or c.get("pursuit_stage") or "icebreak").strip()
            if p_stage not in ("icebreak", "attraction", "comfort", "ready_to_meet", "warm_hold", "archived"):
                p_stage = c.get("pursuit_stage") or "icebreak"
            try:
                h_score = max(0, min(100, int(patch.get("heat_score") if patch.get("heat_score") is not None else c.get("heat_score", 50))))
            except Exception:
                h_score = int(c.get("heat_score", 50))

            loops = list(c.get("open_loops") or [])
            for lp in patch.get("add_open_loops") or []:
                if isinstance(lp, dict) and lp.get("event"):
                    ev = str(lp["event"]).strip()[:60]
                    loops = [x for x in loops if x.get("event") != ev]
                    loops.append({
                        "event": ev,
                        "due_date": str(lp.get("due_date") or "").strip()[:16],
                        "hook": str(lp.get("hook") or "").strip()[:50],
                        "done": False,
                    })
                    changed.append(f"开环:{ev[:12]}")
            loops = loops[-8:]

            npa = next_proactive_at if next_proactive_at is not None else c["next_proactive_at"]
            self._conn.execute(
                """UPDATE contacts SET
                    stage=?, pursuit_stage=?, heat_score=?, open_loops_json=?,
                    assessment=?, persona_portrait=?, preferences_json=?, signals_json=?, hypotheses_json=?,
                    zone=?, tier=?, next_proactive_at=?, updated_at=?
                   WHERE wxid=?""",
                (
                    stage,
                    p_stage,
                    h_score,
                    json.dumps(loops, ensure_ascii=False),
                    assessment,
                    portrait,
                    json.dumps(prefs, ensure_ascii=False),
                    json.dumps(sigs, ensure_ascii=False),
                    json.dumps(hyps, ensure_ascii=False),
                    new_zone,
                    new_tier,
                    float(npa),
                    time.time(),
                    wxid,
                ),
            )
            self._conn.commit()
        return changed

    def get_advisor_overview(self) -> list[dict]:
        out = []
        for c in self.list_contacts():
            pos = sum(1 for s in c["signals"] if s.get("polarity") == "positive")
            neg = sum(1 for s in c["signals"] if s.get("polarity") == "negative")
            out.append({
                "label": c["label"],
                "wxid": c["wxid"],
                "zone": c["zone"],
                "tier": c["tier"],
                "stage": c["stage"],
                "pursuit_stage": c.get("pursuit_stage", "icebreak"),
                "heat_score": int(c.get("heat_score", 50)),
                "expectation_adopted": bool(c.get("expectation_adopted", 1)),
                "open_loops_count": len([x for x in (c.get("open_loops") or []) if not x.get("done")]),
                "goal_expectation": c.get("goal_expectation", ""),
                "allow_proactive": bool(c.get("allow_proactive", 1)),
                "proactive_7d": f"{c.get('proactive_sent_7d',0)}/{c.get('weekly_proactive_max',2)}",
                "inbound_total": c["inbound_total"],
                "outbound_total": c["outbound_twin_total"] + c["outbound_owner_total"],
                "positive_signals": pos,
                "negative_signals": neg,
                "unanswered_proactive": c["unanswered_proactive"],
                "stopped": bool(c["stopped"]),
                "assessment": (c["assessment"] or "")[:80],
            })
        return out

    # ---------------- 消息记录（严格按 wxid 隔离） ----------------
    def record_message(
        self,
        wxid: str,
        direction: str,
        content: str,
        msg_type: str = "文本",
        local_id: int = 0,
        sort_seq: int = 0,
        media_path: str = "",
        created_at: float | None = None,
        is_history: bool = False,
    ) -> bool:
        ts = float(created_at or time.time())
        with self._lock:
            s_seq = int(sort_seq)
            l_id = int(local_id)
            if s_seq == 0 and l_id == 0:
                self._seq_gen += 1
                s_seq = self._seq_gen
            cur = self._conn.execute(
                """INSERT OR IGNORE INTO messages(
                    wxid,local_id,sort_seq,direction,msg_type,content,media_path,is_history,created_at
                ) VALUES(?,?,?,?,?,?,?,?,?)""",
                (wxid, l_id, s_seq, direction, msg_type, content, media_path, 1 if is_history else 0, ts),
            )
            inserted = cur.rowcount > 0
            if inserted and not is_history:
                if direction == "in":
                    self._conn.execute(
                        """UPDATE contacts SET
                            inbound_total=inbound_total+1,
                            last_inbound_at=MAX(last_inbound_at, ?),
                            unanswered_proactive=0,
                            updated_at=?
                           WHERE wxid=?""",
                        (ts, time.time(), wxid),
                    )
                elif direction == "out_twin":
                    self._conn.execute(
                        """UPDATE contacts SET
                            outbound_twin_total=outbound_twin_total+1,
                            last_outbound_at=MAX(last_outbound_at, ?),
                            updated_at=?
                           WHERE wxid=?""",
                        (ts, time.time(), wxid),
                    )
                elif direction == "out_owner":
                    self._conn.execute(
                        """UPDATE contacts SET
                            outbound_owner_total=outbound_owner_total+1,
                            last_outbound_at=MAX(last_outbound_at, ?),
                            updated_at=?
                           WHERE wxid=?""",
                        (ts, time.time(), wxid),
                    )
            self._conn.commit()
            return inserted

    def bump_unanswered_proactive(self, wxid: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE contacts SET unanswered_proactive=unanswered_proactive+1, updated_at=? WHERE wxid=?",
                (time.time(), wxid),
            )
            self._conn.commit()

    def get_thread_messages(self, wxid: str, limit: int = 36) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM messages WHERE wxid=? ORDER BY created_at DESC, id DESC LIMIT ?",
                (wxid, int(limit)),
            ).fetchall()
            out = [dict(r) for r in rows]
            out.reverse()
            return out

    # ---------------- 真实照片目录管理 ----------------
    def register_real_photo(
        self, path: str, filename: str, category: str, caption: str, time_fit: str = "any", source: str = "real"
    ) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO photos_catalog(path,filename,category,caption,time_fit,source,added_at) VALUES(?,?,?,?,?,?,?)",
                (str(path), filename, category or "food", caption.strip(), time_fit or "any", source or "real", time.time()),
            )
            self._conn.commit()

    def list_real_catalog(self, only_real: bool = False) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM photos_catalog ORDER BY added_at DESC").fetchall()
            out = []
            for r in rows:
                d = dict(r)
                if only_real and d.get("source", "real") != "real":
                    continue
                if Path(d["path"]).exists():
                    sent_rows = self._conn.execute("SELECT wxid FROM photo_usage WHERE wxid!='' AND photo_path=?", (d["path"],)).fetchall()
                    d["sent_count"] = len(sent_rows)
                    out.append(d)
            return out

    def delete_real_photo(self, path: str) -> None:
        """只允许删除已登记在册的照片，未登记路径一律拒绝（防止任意文件删除）。"""
        target = str(Path(path).resolve())
        with self._lock:
            rows = self._conn.execute("SELECT path FROM photos_catalog").fetchall()
            known = {str(Path(r[0]).resolve()) for r in rows}
            if target not in known:
                raise ValueError("该路径不在照片目录中，拒绝删除")
            self._conn.execute("DELETE FROM photos_catalog WHERE path=?", (path,))
            self._conn.commit()
        p = Path(target)
        if p.exists():
            try:
                p.unlink()
            except Exception:
                pass

    # ---------------- 决策与提醒 ----------------
    def record_decision(
        self,
        trigger_type: str,
        target_wxid: str,
        target_label: str,
        inbound_msg_count: int,
        model_used: str,
        latency_ms: int,
        decision_items: list[str],
        strategy: str,
        raw_obj: dict,
        escalated: bool = False,
        escalate_kind: str = "",
        owner_intervened: bool = False,
        status: str = "ok",
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO decisions(
                    trigger_type,target_wxid,target_label,inbound_msg_count,model_used,
                    latency_ms,decisions_count,decision_items_json,strategy,raw_json,
                    escalated,escalate_kind,owner_intervened,status,created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    trigger_type,
                    target_wxid,
                    target_label,
                    int(inbound_msg_count),
                    model_used,
                    int(latency_ms),
                    len(decision_items),
                    json.dumps(decision_items, ensure_ascii=False),
                    strategy,
                    json.dumps(raw_obj, ensure_ascii=False),
                    1 if escalated else 0,
                    escalate_kind,
                    1 if owner_intervened else 0,
                    status,
                    time.time(),
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def list_decisions(self, limit: int = 25, wxid: str = "") -> list[dict]:
        with self._lock:
            if wxid:
                rows = self._conn.execute(
                    "SELECT * FROM decisions WHERE target_wxid=? ORDER BY id DESC LIMIT ?",
                    (wxid, int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM decisions ORDER BY id DESC LIMIT ?", (int(limit),)
                ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                try:
                    d["decision_items"] = json.loads(d.get("decision_items_json") or "[]")
                except Exception:
                    d["decision_items"] = []
                out.append(d)
            return out

    def create_alert(
        self,
        wxid: str,
        label: str,
        kind: str,
        summary: str,
        trigger_messages: str = "",
        draft_reply: str = "",
        fact_question: str = "",
        decision_id: int = 0,
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO alerts(
                    wxid,label,kind,summary,trigger_messages,draft_reply,
                    fact_question,decision_id,status,created_at
                ) VALUES(?,?,?,?,?,?,?,?, 'open', ?)""",
                (wxid, label, kind, summary, trigger_messages, draft_reply, fact_question, decision_id, time.time()),
            )
            if decision_id:
                self._conn.execute("UPDATE decisions SET escalated=1, escalate_kind=? WHERE id=?", (kind, decision_id))
            self._conn.commit()
            return int(cur.lastrowid)

    def list_alerts(self, status: str = "open") -> list[dict]:
        with self._lock:
            if status == "all":
                rows = self._conn.execute("SELECT * FROM alerts ORDER BY id DESC LIMIT 50").fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM alerts WHERE status=? ORDER BY id DESC LIMIT 50", (status,)
                ).fetchall()
            return [dict(r) for r in rows]

    def get_alert(self, alert_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM alerts WHERE id=?", (int(alert_id),)).fetchone()
            return dict(row) if row else None

    def resolve_alert(self, alert_id: int, resolution: str, mark_intervened: bool = True) -> None:
        with self._lock:
            row = self._conn.execute("SELECT decision_id FROM alerts WHERE id=?", (int(alert_id),)).fetchone()
            self._conn.execute(
                "UPDATE alerts SET status='resolved', resolution=?, resolved_at=? WHERE id=?",
                (resolution, time.time(), int(alert_id)),
            )
            if mark_intervened and row and row["decision_id"]:
                self._conn.execute("UPDATE decisions SET owner_intervened=1 WHERE id=?", (row["decision_id"],))
            self._conn.commit()

    def record_photo_sent(self, photo_path: str, kind: str, wxid: str, scene_desc: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO photo_usage(photo_path,kind,wxid,scene_desc,sent_at) VALUES(?,?,?,?,?)",
                (str(photo_path), kind, wxid, scene_desc, time.time()),
            )
            self._conn.commit()

    def photos_sent_to(self, wxid: str) -> set[str]:
        with self._lock:
            rows = self._conn.execute("SELECT photo_path FROM photo_usage WHERE wxid=?", (wxid,)).fetchall()
            return {r["photo_path"] for r in rows}

    def generated_count_today(self) -> int:
        """今日真实发生的生图调用次数（按调用记账，与是否发送无关）。"""
        day_start = time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1))
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM photo_usage WHERE kind='gen_call' AND sent_at>=?",
                (day_start,),
            ).fetchone()
            return int(row["n"] if row else 0)

    def record_photo_generated(self, path: str) -> None:
        """记账一次真实生图调用（wxid 留空，不参与任何联系人的已发图去重）。"""
        with self._lock:
            self._conn.execute(
                "INSERT INTO photo_usage(photo_path,kind,wxid,scene_desc,sent_at) VALUES(?,?,?,?,?)",
                (str(path), "gen_call", "", "生图调用记账", time.time()),
            )
            self._conn.commit()

    def get_metrics(self) -> dict:
        with self._lock:
            m_in = self._conn.execute("SELECT COUNT(*) FROM messages WHERE direction='in' AND is_history=0").fetchone()[0]
            m_twin = self._conn.execute("SELECT COUNT(*) FROM messages WHERE direction='out_twin' AND is_history=0").fetchone()[0]
            m_owner = self._conn.execute("SELECT COUNT(*) FROM messages WHERE direction='out_owner' AND is_history=0").fetchone()[0]
            calls = self._conn.execute("SELECT COUNT(*), COALESCE(AVG(decisions_count),0), COALESCE(MAX(decisions_count),0) FROM decisions WHERE status='ok'").fetchone()
            intervened_alerts = self._conn.execute("SELECT COUNT(*) FROM alerts WHERE status='resolved'").fetchone()[0]
            open_alerts = self._conn.execute("SELECT COUNT(*) FROM alerts WHERE status='open'").fetchone()[0]
            return {
                "inbound_messages": int(m_in),
                "twin_sent_messages": int(m_twin),
                "owner_manual_messages": int(m_owner),
                "total_messages": int(m_in + m_twin + m_owner),
                "owner_interventions": int(m_owner + intervened_alerts),
                "open_alerts": int(open_alerts),
                "llm_calls": int(calls[0]),
                "avg_decisions_per_call": round(float(calls[1]), 2),
                "max_decisions_in_single_call": int(calls[2]),
            }
