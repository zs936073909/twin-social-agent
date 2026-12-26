"""决策审计、提醒、个人事实库、今日真实行程、隐私脱敏配置、指标与在线热备导出仓储。"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import sqlite3
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Any

from twin.privacy import DEFAULT_PRIVACY_CONFIG, normalize_privacy_config
from twin.storage.schema import run_with_retry

log = logging.getLogger("twin.storage.audit")


class AuditMixin:
    _conn: sqlite3.Connection
    _lock: threading.RLock
    db_path: Path
    facts_path: Path

    def get_kv(self, k: str, default: str = "") -> str:  # pragma: no cover
        raise NotImplementedError

    def set_kv(self, k: str, v: str) -> None:  # pragma: no cover
        raise NotImplementedError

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
        with self._lock:
            if fact in self.read_facts():
                return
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
        with self._lock:
            lines = self.read_facts()
            kept = [x for x in lines if x != target]
            body = "# 我的事实库\n\n" + "".join(f"- {x}\n" for x in kept)
            self.facts_path.parent.mkdir(parents=True, exist_ok=True)
            self.facts_path.write_text(body, encoding="utf-8")

    # ---------------- 今日真实行程（manual 优先于 auto） ----------------
    def get_today_timeline(self, day: str) -> list[dict[str, Any]]:
        return self.list_today_timeline(day)

    def list_today_timeline(self, day: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """SELECT id, day, slot, fact, COALESCE(source, 'auto') AS source, source_wxid, created_at
                     FROM daily_timeline
                    WHERE day=?
                 ORDER BY CASE WHEN COALESCE(source, 'auto')='manual' THEN 0 ELSE 1 END ASC, id ASC""",
                (day,),
            ).fetchall()
            return [dict(r) for r in rows]

    def add_today_anchor(
        self, day: str, slot: str, fact: str, source_wxid: str = "", source: str = "auto"
    ) -> dict[str, Any] | None:
        clean_fact = (fact or "").strip()
        if not clean_fact:
            return None
        clean_source = "manual" if source == "manual" else "auto"
        now = time.time()

        def _write() -> dict[str, Any] | None:
            with self._lock:
                existing = self._conn.execute(
                    "SELECT id, day, slot, fact, source, source_wxid, created_at FROM daily_timeline WHERE day=? AND fact=?",
                    (day, clean_fact),
                ).fetchone()
                if existing:
                    # manual 可以覆盖升级 auto 同名条目
                    if clean_source == "manual" and existing["source"] != "manual":
                        self._conn.execute(
                            "UPDATE daily_timeline SET source='manual', slot=? WHERE id=?",
                            (slot or existing["slot"], int(existing["id"])),
                        )
                        self._conn.commit()
                        row = self._conn.execute("SELECT * FROM daily_timeline WHERE id=?", (int(existing["id"]),)).fetchone()
                        return dict(row) if row else dict(existing)
                    return dict(existing)
                cur = self._conn.execute(
                    "INSERT INTO daily_timeline(day,slot,fact,source,source_wxid,created_at) VALUES(?,?,?,?,?,?)",
                    (day, slot or "today", clean_fact, clean_source, source_wxid, now),
                )
                self._conn.commit()
                return {
                    "id": int(cur.lastrowid or 0),
                    "day": day,
                    "slot": slot or "today",
                    "fact": clean_fact,
                    "source": clean_source,
                    "source_wxid": source_wxid,
                    "created_at": now,
                }

        return run_with_retry(_write)

    def update_today_anchor(self, entry_id: int, slot: str, fact: str) -> dict[str, Any] | None:
        clean_fact = (fact or "").strip()
        if not clean_fact:
            return None

        def _write() -> dict[str, Any] | None:
            with self._lock:
                cur = self._conn.execute(
                    "UPDATE daily_timeline SET slot=?, fact=?, source='manual' WHERE id=?",
                    (slot or "today", clean_fact, int(entry_id)),
                )
                self._conn.commit()
                if not cur.rowcount:
                    return None
                row = self._conn.execute("SELECT * FROM daily_timeline WHERE id=?", (int(entry_id),)).fetchone()
                return dict(row) if row else None

        return run_with_retry(_write)

    def delete_today_anchor(self, entry_id: int) -> bool:
        def _write() -> bool:
            with self._lock:
                cur = self._conn.execute("DELETE FROM daily_timeline WHERE id=?", (int(entry_id),))
                self._conn.commit()
                return bool(cur.rowcount and cur.rowcount > 0)

        return run_with_retry(_write)

    # ---------------- 隐私脱敏配置 ----------------
    def get_privacy_redaction_config(self) -> dict[str, bool]:
        raw = self.get_kv("privacy_redaction_json", "")
        if not raw:
            return dict(DEFAULT_PRIVACY_CONFIG)
        try:
            parsed = json.loads(raw)
            return normalize_privacy_config(parsed if isinstance(parsed, dict) else None)
        except (json.JSONDecodeError, TypeError):
            return dict(DEFAULT_PRIVACY_CONFIG)

    def save_privacy_redaction_config(self, cfg: dict[str, Any]) -> dict[str, bool]:
        cur = self.get_privacy_redaction_config()
        merged = {**cur, **(cfg or {})}
        norm = normalize_privacy_config(merged)
        self.set_kv("privacy_redaction_json", json.dumps(norm, ensure_ascii=False))
        return norm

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
        def _write() -> int:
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
                return int(cur.lastrowid or 0)

        return run_with_retry(_write)

    def list_decisions(self, limit: int = 25, wxid: str = "") -> list[dict[str, Any]]:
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
            except (json.JSONDecodeError, TypeError):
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
        def _write() -> int:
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
                return int(cur.lastrowid or 0)

        return run_with_retry(_write)

    def list_alerts(self, status: str = "open") -> list[dict[str, Any]]:
        with self._lock:
            if status == "all":
                rows = self._conn.execute("SELECT * FROM alerts ORDER BY id DESC LIMIT 50").fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM alerts WHERE status=? ORDER BY id DESC LIMIT 50", (status,)
                ).fetchall()
            return [dict(r) for r in rows]

    def get_alert(self, alert_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM alerts WHERE id=?", (int(alert_id),)).fetchone()
            return dict(row) if row else None

    def resolve_alert(self, alert_id: int, resolution: str, mark_intervened: bool = True) -> None:
        def _write() -> None:
            with self._lock:
                row = self._conn.execute("SELECT decision_id FROM alerts WHERE id=?", (int(alert_id),)).fetchone()
                self._conn.execute(
                    "UPDATE alerts SET status='resolved', resolution=?, resolved_at=? WHERE id=?",
                    (resolution, time.time(), int(alert_id)),
                )
                if mark_intervened and row and row["decision_id"]:
                    self._conn.execute("UPDATE decisions SET owner_intervened=1 WHERE id=?", (row["decision_id"],))
                self._conn.commit()

        run_with_retry(_write)

    # ---------------- 全局统计 & 在线热备导出 ----------------
    def get_metrics(self) -> dict[str, Any]:
        with self._lock:
            m_in = self._conn.execute("SELECT COUNT(*) FROM messages WHERE direction='in' AND is_history=0").fetchone()[0]
            m_twin = self._conn.execute("SELECT COUNT(*) FROM messages WHERE direction='out_twin' AND is_history=0").fetchone()[0]
            m_owner = self._conn.execute("SELECT COUNT(*) FROM messages WHERE direction='out_owner' AND is_history=0").fetchone()[0]
            calls = self._conn.execute(
                "SELECT COUNT(*), COALESCE(AVG(decisions_count),0), COALESCE(MAX(decisions_count),0) FROM decisions WHERE status='ok'"
            ).fetchone()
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

    def export_backup(self, dest_path: Path | None = None, include_secrets: bool = False) -> dict[str, Any]:
        """在线热备导出 SQLite 数据库（默认脱敏移除 api_key）与 facts.md 为 ZIP 包。"""
        ts_str = time.strftime("%Y%m%d_%H%M%S")
        filename = f"twin_backup_{ts_str}.zip"
        with tempfile.TemporaryDirectory() as td:
            snap_db = Path(td) / "twin.sqlite3"
            with self._lock:
                dst_conn = sqlite3.connect(str(snap_db))
                try:
                    self._conn.backup(dst_conn)
                    if not include_secrets:
                        dst_conn.execute("UPDATE llm_providers SET api_key=''")
                        dst_conn.commit()
                finally:
                    dst_conn.close()
            buf = io.BytesIO()
            manifest = {
                "exported_at": time.time(),
                "include_secrets": bool(include_secrets),
                "has_facts": self.facts_path.is_file(),
            }
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.write(snap_db, arcname="twin.sqlite3")
                if self.facts_path.is_file():
                    zf.write(self.facts_path, arcname="facts.md")
                zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            data = buf.getvalue()

        sha = hashlib.sha256(data).hexdigest()
        result: dict[str, Any] = {
            "ok": True,
            "filename": filename,
            "size_bytes": len(data),
            "sha256": sha,
            "include_secrets": bool(include_secrets),
        }
        if dest_path is not None:
            out_p = Path(dest_path)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_bytes(data)
            result["path"] = str(out_p)
        else:
            result["bytes"] = data
        return result
