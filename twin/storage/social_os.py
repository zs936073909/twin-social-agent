"""Twin v2 Personal Social OS 存储混入：万能投喂箱、私人弹药库、1-hop 关系防漏嘴墙与语气改写学习日志。"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from typing import Any

from twin.storage.schema import run_with_retry

ALLOWED_DROP_SCENES = ("wechat", "douyin", "xiaohongshu", "qq", "bilibili", "offline", "note")
ALLOWED_AMMO_PLATFORMS = ("douyin", "xiaohongshu", "bilibili", "wechat", "note", "photo")
ALLOWED_AMMO_VIBES = ("humorous", "warm", "insight", "aesthetic", "casual")
ALLOWED_RELATION_KINDS = ("introduced_by", "colleague", "mutual_friend", "family", "same_circle", "do_not_leak")
ALLOWED_STYLE_TIERS = ("restrained", "playful", "warm")


def _safe_json_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if not raw:
        return []
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, list) else []
    except (json.JSONDecodeError, TypeError):
        return []


def _drop_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "wxid": str(row["wxid"] or ""),
        "source_scene": str(row["source_scene"] or "note"),
        "raw_text": str(row["raw_text"] or ""),
        "extracted_url": str(row["extracted_url"] or ""),
        "parsed_summary": str(row["parsed_summary"] or ""),
        "parsed_facts": _safe_json_list(row["parsed_facts_json"]),
        "parsed_loops": _safe_json_list(row["parsed_loops_json"]),
        "parsed_relations": _safe_json_list(row["parsed_relations_json"]),
        "parsed_tags": _safe_json_list(row["parsed_tags_json"]),
        "status": str(row["status"] or "pending"),
        "created_at": float(row["created_at"] or 0),
    }


def _ammo_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "title": str(row["title"] or ""),
        "url": str(row["url"] or ""),
        "source_platform": str(row["source_platform"] or "note"),
        "summary": str(row["summary"] or ""),
        "tags": _safe_json_list(row["tags_json"]),
        "vibe": str(row["vibe"] or "casual"),
        "used_count": int(row["used_count"] or 0),
        "created_at": float(row["created_at"] or 0),
    }


class SocialOSMixin:
    """挂接在 Store 上的 v2 Social OS 持久化操作。"""

    _lock: threading.RLock
    _conn: sqlite3.Connection

    # ---------------- 万能投喂箱 (Drop Box) ----------------
    def add_social_drop(
        self,
        *,
        raw_text: str,
        wxid: str = "",
        source_scene: str = "note",
        extracted_url: str = "",
        parsed_summary: str = "",
        parsed_facts: list[str] | None = None,
        parsed_loops: list[dict[str, Any]] | None = None,
        parsed_relations: list[dict[str, Any]] | None = None,
        parsed_tags: list[str] | None = None,
    ) -> dict[str, Any]:
        scene = source_scene if source_scene in ALLOWED_DROP_SCENES else "note"
        now = time.time()

        def _write() -> dict[str, Any]:
            with self._lock:
                cur = self._conn.execute(
                    """INSERT INTO social_drops(
                        wxid, source_scene, raw_text, extracted_url, parsed_summary,
                        parsed_facts_json, parsed_loops_json, parsed_relations_json,
                        parsed_tags_json, status, created_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        str(wxid or "").strip(),
                        scene,
                        str(raw_text or "").strip()[:4000],
                        str(extracted_url or "").strip()[:1000],
                        str(parsed_summary or "").strip()[:400],
                        json.dumps(parsed_facts or [], ensure_ascii=False),
                        json.dumps(parsed_loops or [], ensure_ascii=False),
                        json.dumps(parsed_relations or [], ensure_ascii=False),
                        json.dumps(parsed_tags or [], ensure_ascii=False),
                        "pending",
                        now,
                    ),
                )
                self._conn.commit()
                row = self._conn.execute("SELECT * FROM social_drops WHERE id=?", (cur.lastrowid,)).fetchone()
                assert row is not None
                return _drop_to_dict(row)

        return run_with_retry(_write)

    def get_social_drop(self, drop_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM social_drops WHERE id=?", (int(drop_id),)).fetchone()
            return _drop_to_dict(row) if row else None

    def list_social_drops(self, status: str = "", limit: int = 50) -> list[dict[str, Any]]:
        lim = max(1, min(200, int(limit)))
        with self._lock:
            if status:
                rows = self._conn.execute(
                    "SELECT * FROM social_drops WHERE status=? ORDER BY created_at DESC, id DESC LIMIT ?",
                    (status, lim),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM social_drops ORDER BY created_at DESC, id DESC LIMIT ?",
                    (lim,),
                ).fetchall()
            return [_drop_to_dict(r) for r in rows]

    def update_social_drop_status(self, drop_id: int, status: str, wxid: str | None = None) -> dict[str, Any] | None:
        if status not in ("pending", "applied", "dismissed"):
            raise ValueError(f"非法投喂状态：{status}")

        def _write() -> dict[str, Any] | None:
            with self._lock:
                if wxid is not None:
                    self._conn.execute(
                        "UPDATE social_drops SET status=?, wxid=? WHERE id=?",
                        (status, str(wxid).strip(), int(drop_id)),
                    )
                else:
                    self._conn.execute(
                        "UPDATE social_drops SET status=? WHERE id=?",
                        (status, int(drop_id)),
                    )
                self._conn.commit()
                row = self._conn.execute("SELECT * FROM social_drops WHERE id=?", (int(drop_id),)).fetchone()
                return _drop_to_dict(row) if row else None

        return run_with_retry(_write)

    # ---------------- 私人社交弹药库 (Ammo Library) ----------------
    def add_ammo_item(
        self,
        *,
        title: str,
        url: str = "",
        source_platform: str = "note",
        summary: str = "",
        tags: list[str] | None = None,
        vibe: str = "casual",
    ) -> dict[str, Any]:
        clean_title = str(title or "").strip()[:160]
        if not clean_title:
            raise ValueError("弹药标题不能为空")
        plat = source_platform if source_platform in ALLOWED_AMMO_PLATFORMS else "note"
        clean_vibe = vibe if vibe in ALLOWED_AMMO_VIBES else "casual"
        clean_tags = [str(t).strip()[:24] for t in (tags or []) if str(t).strip()][:12]
        now = time.time()

        def _write() -> dict[str, Any]:
            with self._lock:
                cur = self._conn.execute(
                    """INSERT INTO ammo_library(title, url, source_platform, summary, tags_json, vibe, used_count, created_at)
                       VALUES(?,?,?,?,?,?,0,?)""",
                    (
                        clean_title,
                        str(url or "").strip()[:1000],
                        plat,
                        str(summary or "").strip()[:600],
                        json.dumps(clean_tags, ensure_ascii=False),
                        clean_vibe,
                        now,
                    ),
                )
                self._conn.commit()
                row = self._conn.execute("SELECT * FROM ammo_library WHERE id=?", (cur.lastrowid,)).fetchone()
                assert row is not None
                return _ammo_to_dict(row)

        return run_with_retry(_write)

    def list_ammo_items(self, limit: int = 100) -> list[dict[str, Any]]:
        lim = max(1, min(300, int(limit)))
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ammo_library ORDER BY created_at DESC, id DESC LIMIT ?",
                (lim,),
            ).fetchall()
            return [_ammo_to_dict(r) for r in rows]

    def delete_ammo_item(self, ammo_id: int) -> bool:
        def _write() -> bool:
            with self._lock:
                cur = self._conn.execute("DELETE FROM ammo_library WHERE id=?", (int(ammo_id),))
                self._conn.commit()
                return cur.rowcount > 0

        return run_with_retry(_write)

    def mark_ammo_used(self, ammo_id: int, wxid: str, caption: str = "") -> dict[str, Any]:
        now = time.time()

        def _write() -> dict[str, Any]:
            with self._lock:
                exists = self._conn.execute("SELECT id FROM ammo_library WHERE id=?", (int(ammo_id),)).fetchone()
                if not exists:
                    raise ValueError(f"弹药不存在：{ammo_id}")
                self._conn.execute(
                    "INSERT INTO ammo_usage(ammo_id, wxid, caption, sent_at) VALUES(?,?,?,?)",
                    (int(ammo_id), str(wxid).strip(), str(caption or "").strip()[:500], now),
                )
                self._conn.execute(
                    "UPDATE ammo_library SET used_count = used_count + 1 WHERE id=?",
                    (int(ammo_id),),
                )
                self._conn.commit()
                return {"ok": True, "ammo_id": int(ammo_id), "wxid": str(wxid).strip()}

        return run_with_retry(_write)

    def ammo_ids_used_for(self, wxid: str) -> set[int]:
        with self._lock:
            rows = self._conn.execute("SELECT DISTINCT ammo_id FROM ammo_usage WHERE wxid=?", (wxid,)).fetchall()
            return {int(r["ammo_id"]) for r in rows}

    # ---------------- 1-hop 关系链与防漏嘴隔离墙 ----------------
    def save_person_relation(
        self,
        *,
        src_wxid: str,
        dst_wxid: str,
        relation_kind: str = "mutual_friend",
        note: str = "",
        do_not_leak: bool = False,
    ) -> dict[str, Any]:
        src = str(src_wxid or "").strip()
        dst = str(dst_wxid or "").strip()
        if not src or not dst or src == dst:
            raise ValueError("关联关系需要两个不同的联系人")
        kind = relation_kind if relation_kind in ALLOWED_RELATION_KINDS else "mutual_friend"
        leak_flag = 1 if (do_not_leak or kind == "do_not_leak") else 0
        # 无向对称存储：统一按字典序规范化 src/dst 防止 A-B 与 B-A 重复
        if kind != "introduced_by" and src > dst:
            src, dst = dst, src
        now = time.time()

        def _write() -> dict[str, Any]:
            with self._lock:
                self._conn.execute(
                    """INSERT INTO person_relations(src_wxid, dst_wxid, relation_kind, note, do_not_leak, created_at)
                       VALUES(?,?,?,?,?,?)
                       ON CONFLICT(src_wxid, dst_wxid, relation_kind)
                       DO UPDATE SET note=excluded.note, do_not_leak=excluded.do_not_leak""",
                    (src, dst, kind, str(note or "").strip()[:300], leak_flag, now),
                )
                self._conn.commit()
                row = self._conn.execute(
                    "SELECT * FROM person_relations WHERE src_wxid=? AND dst_wxid=? AND relation_kind=?",
                    (src, dst, kind),
                ).fetchone()
                assert row is not None
                return {
                    "id": int(row["id"]),
                    "src_wxid": str(row["src_wxid"]),
                    "dst_wxid": str(row["dst_wxid"]),
                    "relation_kind": str(row["relation_kind"]),
                    "note": str(row["note"] or ""),
                    "do_not_leak": bool(row["do_not_leak"]),
                    "created_at": float(row["created_at"] or 0),
                }

        return run_with_retry(_write)

    def list_person_relations(self, wxid: str = "") -> list[dict[str, Any]]:
        with self._lock:
            if wxid:
                rows = self._conn.execute(
                    "SELECT * FROM person_relations WHERE src_wxid=? OR dst_wxid=? ORDER BY do_not_leak DESC, id DESC",
                    (wxid, wxid),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM person_relations ORDER BY do_not_leak DESC, id DESC"
                ).fetchall()
            return [
                {
                    "id": int(r["id"]),
                    "src_wxid": str(r["src_wxid"]),
                    "dst_wxid": str(r["dst_wxid"]),
                    "relation_kind": str(r["relation_kind"]),
                    "note": str(r["note"] or ""),
                    "do_not_leak": bool(r["do_not_leak"]),
                    "created_at": float(r["created_at"] or 0),
                }
                for r in rows
            ]

    def delete_person_relation(self, rel_id: int) -> bool:
        def _write() -> bool:
            with self._lock:
                cur = self._conn.execute("DELETE FROM person_relations WHERE id=?", (int(rel_id),))
                self._conn.commit()
                return cur.rowcount > 0

        return run_with_retry(_write)

    # ---------------- 风格棱镜改写学习日志 (Tone Edits) ----------------
    def record_tone_edit(
        self,
        *,
        wxid: str,
        style_tier: str,
        original_draft: str,
        final_text: str,
        diff_summary: str = "",
    ) -> dict[str, Any]:
        tier = style_tier if style_tier in ALLOWED_STYLE_TIERS else "playful"
        orig = str(original_draft or "").strip()
        final = str(final_text or "").strip()
        delta = len(final) - len(orig)
        now = time.time()

        def _write() -> dict[str, Any]:
            with self._lock:
                cur = self._conn.execute(
                    """INSERT INTO tone_edits(wxid, style_tier, original_draft, final_text, diff_summary, len_delta, created_at)
                       VALUES(?,?,?,?,?,?,?)""",
                    (str(wxid).strip(), tier, orig[:500], final[:500], str(diff_summary or "").strip()[:240], delta, now),
                )
                self._conn.commit()
                return {
                    "id": int(cur.lastrowid or 0),
                    "wxid": str(wxid).strip(),
                    "style_tier": tier,
                    "original_draft": orig[:500],
                    "final_text": final[:500],
                    "diff_summary": str(diff_summary or "").strip()[:240],
                    "len_delta": delta,
                    "created_at": now,
                }

        return run_with_retry(_write)

    def list_tone_edits(self, wxid: str, limit: int = 30) -> list[dict[str, Any]]:
        lim = max(1, min(100, int(limit)))
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tone_edits WHERE wxid=? ORDER BY created_at DESC, id DESC LIMIT ?",
                (wxid, lim),
            ).fetchall()
            return [
                {
                    "id": int(r["id"]),
                    "wxid": str(r["wxid"]),
                    "style_tier": str(r["style_tier"]),
                    "original_draft": str(r["original_draft"]),
                    "final_text": str(r["final_text"]),
                    "diff_summary": str(r["diff_summary"]),
                    "len_delta": int(r["len_delta"] or 0),
                    "created_at": float(r["created_at"] or 0),
                }
                for r in rows
            ]

    def purge_social_os_for_contact(self, wxid: str) -> dict[str, int]:
        """在 purge_contact 时一并彻底清除 Social OS v2 关联数据。"""
        counts: dict[str, int] = {}
        with self._lock:
            counts["social_drops"] = self._conn.execute("DELETE FROM social_drops WHERE wxid=?", (wxid,)).rowcount
            counts["ammo_usage"] = self._conn.execute("DELETE FROM ammo_usage WHERE wxid=?", (wxid,)).rowcount
            counts["person_relations"] = self._conn.execute(
                "DELETE FROM person_relations WHERE src_wxid=? OR dst_wxid=?", (wxid, wxid)
            ).rowcount
            counts["tone_edits"] = self._conn.execute("DELETE FROM tone_edits WHERE wxid=?", (wxid,)).rowcount
            self._conn.commit()
        return counts
