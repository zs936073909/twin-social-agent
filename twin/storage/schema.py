"""SQLite Schema、增量迁移、连接配置（WAL + busy_timeout）与并发锁重试。"""
from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

T = TypeVar("T")

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=5000;
PRAGMA foreign_keys=ON;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS contacts (
    wxid TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    nickname TEXT DEFAULT '',
    relation_type TEXT DEFAULT 'dating',   -- dating | friend | work | family
    tier TEXT DEFAULT 'keep',              -- push | keep | down | paused
    zone TEXT DEFAULT 'insufficient_evidence', -- mutual | insufficient_evidence | imbalanced | rejected
    mbti TEXT DEFAULT '',
    subjective_score TEXT DEFAULT '',
    background TEXT DEFAULT '',
    goal_expectation TEXT DEFAULT '自然日常相处，看互动反馈决定深浅',
    expectation_adopted INTEGER DEFAULT 1,
    persona_portrait TEXT DEFAULT '',
    chat_playbook TEXT DEFAULT '',
    allow_proactive INTEGER DEFAULT 1,
    weekly_proactive_max INTEGER DEFAULT 2,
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
    is_recalled INTEGER DEFAULT 0,
    quote_summary TEXT DEFAULT '',
    media_meta_json TEXT DEFAULT '{}',
    created_at REAL NOT NULL,
    UNIQUE(wxid, sort_seq, local_id, direction)
);
CREATE INDEX IF NOT EXISTS idx_messages_wxid_id ON messages(wxid, id);
CREATE INDEX IF NOT EXISTS idx_messages_wxid_created ON messages(wxid, created_at DESC, id DESC);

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
CREATE INDEX IF NOT EXISTS idx_decisions_wxid_ts ON decisions(target_wxid, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_decisions_trigger_ts ON decisions(trigger_type, status, created_at DESC);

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
CREATE INDEX IF NOT EXISTS idx_alerts_wxid_status ON alerts(wxid, status);

CREATE TABLE IF NOT EXISTS photos_catalog (
    path TEXT PRIMARY KEY,
    filename TEXT NOT NULL,
    category TEXT DEFAULT 'food',          -- food | scenery | hobby | funny
    caption TEXT DEFAULT '',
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
CREATE INDEX IF NOT EXISTS idx_photo_usage_path ON photo_usage(photo_path);
CREATE INDEX IF NOT EXISTS idx_photo_usage_wxid ON photo_usage(wxid);
CREATE INDEX IF NOT EXISTS idx_photo_usage_kind_ts ON photo_usage(kind, sent_at);

CREATE TABLE IF NOT EXISTS daily_timeline (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    slot TEXT NOT NULL,
    fact TEXT NOT NULL,
    source TEXT DEFAULT 'auto',            -- manual | auto
    source_wxid TEXT DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_daily_timeline_day ON daily_timeline(day, id);

CREATE TABLE IF NOT EXISTS llm_providers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    preset TEXT DEFAULT 'custom',
    kind TEXT DEFAULT 'chat',              -- chat | image
    base_url TEXT NOT NULL,
    api_key TEXT DEFAULT '',
    model TEXT NOT NULL,
    priority INTEGER DEFAULT 10,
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

CREATE TABLE IF NOT EXISTS pending_batches (
    wxid TEXT PRIMARY KEY,
    label TEXT DEFAULT '',
    first_at REAL NOT NULL,
    due_at REAL NOT NULL,
    messages_json TEXT NOT NULL DEFAULT '[]',
    max_seq INTEGER DEFAULT 0,
    status TEXT DEFAULT 'waiting',         -- waiting | processing
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS drafts (
    wxid TEXT PRIMARY KEY,
    draft_id TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    status TEXT DEFAULT 'pending',         -- pending | sent | dismissed
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS send_leases (
    wxid TEXT PRIMARY KEY,
    lease_token TEXT NOT NULL,
    owner_pid INTEGER NOT NULL,
    expires_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS guard_exemptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    wxid TEXT NOT NULL,
    kind TEXT NOT NULL,                    -- refusal | invite_meet_relation | coldness
    phrase TEXT DEFAULT '',
    msg_id INTEGER DEFAULT 0,
    reason TEXT DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_guard_exemptions_wxid ON guard_exemptions(wxid);

CREATE TABLE IF NOT EXISTS turn_outcomes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    decision_id INTEGER DEFAULT 0,
    wxid TEXT NOT NULL,
    direction TEXT DEFAULT 'out_twin',
    trigger_type TEXT DEFAULT 'inbound_batch',
    strategy TEXT DEFAULT '',
    model_used TEXT DEFAULT '',
    tactics_json TEXT DEFAULT '[]',
    relation_type TEXT DEFAULT 'dating',
    sent_msg_id INTEGER DEFAULT 0,
    sent_ts REAL NOT NULL,
    heat_before INTEGER DEFAULT 50,
    heat_after INTEGER,
    replied INTEGER DEFAULT 0,
    reply_latency_s REAL,
    reply_tone TEXT DEFAULT '',
    reply_msg_id INTEGER DEFAULT 0,
    reply_ts REAL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_turn_outcomes_wxid_ts ON turn_outcomes(wxid, sent_ts DESC);

-- Twin v2 Personal Social OS 核心表
CREATE TABLE IF NOT EXISTS social_drops (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    wxid TEXT DEFAULT '',
    source_scene TEXT DEFAULT 'note',      -- wechat | douyin | xiaohongshu | qq | bilibili | offline | note
    raw_text TEXT NOT NULL,
    extracted_url TEXT DEFAULT '',
    parsed_summary TEXT DEFAULT '',
    parsed_facts_json TEXT DEFAULT '[]',
    parsed_loops_json TEXT DEFAULT '[]',
    parsed_relations_json TEXT DEFAULT '[]',
    parsed_tags_json TEXT DEFAULT '[]',
    status TEXT DEFAULT 'pending',         -- pending | applied | dismissed
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_social_drops_status_ts ON social_drops(status, created_at DESC);

CREATE TABLE IF NOT EXISTS ammo_library (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    url TEXT DEFAULT '',
    source_platform TEXT DEFAULT 'note',   -- douyin | xiaohongshu | bilibili | wechat | note | photo
    summary TEXT DEFAULT '',
    tags_json TEXT DEFAULT '[]',
    vibe TEXT DEFAULT 'casual',            -- humorous | warm | insight | aesthetic | casual
    used_count INTEGER DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ammo_library_ts ON ammo_library(created_at DESC);

CREATE TABLE IF NOT EXISTS ammo_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ammo_id INTEGER NOT NULL,
    wxid TEXT NOT NULL,
    caption TEXT DEFAULT '',
    sent_at REAL NOT NULL,
    FOREIGN KEY (ammo_id) REFERENCES ammo_library(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_ammo_usage_wxid ON ammo_usage(wxid, ammo_id);

CREATE TABLE IF NOT EXISTS person_relations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    src_wxid TEXT NOT NULL,
    dst_wxid TEXT NOT NULL,
    relation_kind TEXT DEFAULT 'mutual_friend', -- introduced_by | colleague | mutual_friend | family | same_circle | do_not_leak
    note TEXT DEFAULT '',
    do_not_leak INTEGER DEFAULT 0,
    created_at REAL NOT NULL,
    UNIQUE(src_wxid, dst_wxid, relation_kind)
);
CREATE INDEX IF NOT EXISTS idx_person_relations_src ON person_relations(src_wxid);
CREATE INDEX IF NOT EXISTS idx_person_relations_dst ON person_relations(dst_wxid);

CREATE TABLE IF NOT EXISTS tone_edits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    wxid TEXT NOT NULL,
    style_tier TEXT DEFAULT 'playful',     -- restrained | playful | warm
    original_draft TEXT NOT NULL,
    final_text TEXT NOT NULL,
    diff_summary TEXT DEFAULT '',
    len_delta INTEGER DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tone_edits_wxid_ts ON tone_edits(wxid, created_at DESC);
"""

MIGRATE_CONTACT_COLS: dict[str, str] = {
    "relation_type": "TEXT DEFAULT 'dating'",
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

MIGRATE_MESSAGE_COLS: dict[str, str] = {
    "is_history": "INTEGER DEFAULT 0",
    "is_recalled": "INTEGER DEFAULT 0",
    "quote_summary": "TEXT DEFAULT ''",
    "media_meta_json": "TEXT DEFAULT '{}'",
}


def open_connection(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=10.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


def run_with_retry(fn: Callable[[], T], *, retries: int = 5, base_sleep: float = 0.05) -> T:
    """在多进程共享 SQLite 遇短暂 locked/busy 时做指数退避重试。"""
    for attempt in range(retries):
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if ("locked" in msg or "busy" in msg) and attempt < retries - 1:
                time.sleep(base_sleep * (2**attempt))
                continue
            raise
    return fn()


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def init_and_migrate(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    c_cols = _table_columns(conn, "contacts")
    for col, ddl in MIGRATE_CONTACT_COLS.items():
        if col not in c_cols:
            conn.execute(f"ALTER TABLE contacts ADD COLUMN {col} {ddl}")
    m_cols = _table_columns(conn, "messages")
    for col, ddl in MIGRATE_MESSAGE_COLS.items():
        if col not in m_cols:
            conn.execute(f"ALTER TABLE messages ADD COLUMN {col} {ddl}")
    p_cols = _table_columns(conn, "photos_catalog")
    if "source" not in p_cols:
        conn.execute("ALTER TABLE photos_catalog ADD COLUMN source TEXT DEFAULT 'real'")
    t_cols = _table_columns(conn, "daily_timeline")
    if "source" not in t_cols:
        conn.execute("ALTER TABLE daily_timeline ADD COLUMN source TEXT DEFAULT 'auto'")

    # 显式补齐默认开关：自动值守默认关闭（确认模式），关掉页面同时退出后台默认开启
    conn.execute("INSERT OR IGNORE INTO kv(k,v) VALUES('auto_enabled','0')")
    conn.execute("INSERT OR IGNORE INTO kv(k,v) VALUES('exit_on_window_close','1')")
    conn.execute("INSERT OR IGNORE INTO kv(k,v) VALUES('llm_routing_strategy','priority')")
    conn.execute("INSERT OR IGNORE INTO kv(k,v) VALUES('llm_auto_probe_failed','1')")
    conn.commit()
