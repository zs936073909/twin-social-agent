"""联系人档案、关系类型、开环事件生命周期、豁免白名单与彻底清理仓储。"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from typing import Any

from twin.models import OpenLoop, _safe_int, normalize_relation_type
from twin.storage.schema import run_with_retry

log = logging.getLogger("twin.storage.contacts")

_MAX_OPEN_LOOPS = 20
_MAX_CLOSED_LOOPS = 12


def _normalize_loops(raw_loops: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_loops, list):
        return []
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in raw_loops:
        if not isinstance(item, dict) or not str(item.get("event") or "").strip():
            continue
        lp = OpenLoop.from_dict(item)
        while lp.id in seen_ids:
            lp = OpenLoop.from_dict({**lp.to_dict(), "id": ""})
        seen_ids.add(lp.id)
        out.append(lp.to_dict())
    return out


def _cap_loops(loops: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """优先保留全部未完成开环（最多 20 条），已结项开环仅保留最近 12 条。"""
    open_items = [x for x in loops if x.get("status", "open") == "open" and not x.get("done")]
    closed_items = [x for x in loops if x.get("status", "open") != "open" or x.get("done")]
    kept_open = sorted(open_items, key=lambda x: float(x.get("updated_at") or x.get("created_at") or 0))[-_MAX_OPEN_LOOPS:]
    kept_closed = sorted(closed_items, key=lambda x: float(x.get("done_at") or x.get("updated_at") or 0))[-_MAX_CLOSED_LOOPS:]
    return kept_open + kept_closed


class ContactsMixin:
    _conn: sqlite3.Connection
    _lock: threading.RLock

    def proactive_count_last_7d(self, wxid: str) -> int:
        since = time.time() - 7 * 86400
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM decisions WHERE target_wxid=? AND trigger_type='proactive' AND status='ok' AND created_at>=?",
                (wxid, since),
            ).fetchone()
            return int(row[0]) if row else 0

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
        relation_type: str = "dating",
    ) -> dict[str, Any]:
        now = time.time()
        rel = normalize_relation_type(relation_type)

        def _write() -> None:
            with self._lock:
                row = self._conn.execute("SELECT wxid FROM contacts WHERE wxid=?", (wxid,)).fetchone()
                if row is None:
                    self._conn.execute(
                        """INSERT INTO contacts(
                            wxid,label,nickname,relation_type,background,goal_expectation,mbti,subjective_score,
                            watermark_seq,next_proactive_at,updated_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            wxid,
                            label,
                            nickname,
                            rel,
                            background,
                            goal_expectation or "自然日常相处，看互动反馈决定深浅",
                            mbti,
                            str(subjective_score or ""),
                            int(initial_watermark),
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

        run_with_retry(_write)
        return self.get_contact(wxid)  # type: ignore[return-value]

    def update_contact_dossier(self, wxid: str, fields: dict[str, Any]) -> dict[str, Any] | None:
        allowed = {
            "relation_type", "background", "goal_expectation", "expectation_adopted",
            "persona_portrait", "chat_playbook", "allow_proactive", "weekly_proactive_max",
            "when_to_proactive", "when_not_proactive", "photo_rule", "mbti", "subjective_score",
            "stage", "pursuit_stage", "heat_score", "assessment", "zone", "tier",
        }
        sets: list[str] = []
        vals: list[Any] = []
        for k, v in fields.items():
            if k in allowed and v is not None:
                sets.append(f"{k}=?")
                if k == "relation_type":
                    vals.append(normalize_relation_type(v))
                elif k in ("allow_proactive", "weekly_proactive_max", "expectation_adopted", "heat_score"):
                    iv = _safe_int(v, 0)
                    if k == "heat_score":
                        iv = max(0, min(100, iv))
                    vals.append(iv)
                else:
                    vals.append(str(v).strip())
        if "preferences" in fields and isinstance(fields["preferences"], list):
            sets.append("preferences_json=?")
            vals.append(json.dumps([str(x).strip() for x in fields["preferences"] if str(x).strip()], ensure_ascii=False))
        if "open_loops" in fields and isinstance(fields["open_loops"], list):
            normalized = _cap_loops(_normalize_loops(fields["open_loops"]))
            sets.append("open_loops_json=?")
            vals.append(json.dumps(normalized, ensure_ascii=False))
        if "strategy_report" in fields and isinstance(fields["strategy_report"], dict):
            sets.append("strategy_report_json=?")
            vals.append(json.dumps(fields["strategy_report"], ensure_ascii=False))
        if not sets:
            return self.get_contact(wxid)
        sets.append("updated_at=?")
        vals.append(time.time())
        vals.append(wxid)

        def _write() -> None:
            with self._lock:
                self._conn.execute(f"UPDATE contacts SET {', '.join(sets)} WHERE wxid=?", tuple(vals))
                self._conn.commit()

        run_with_retry(_write)
        return self.get_contact(wxid)

    def remove_contact(self, wxid: str) -> None:
        def _write() -> None:
            with self._lock:
                self._conn.execute("DELETE FROM contacts WHERE wxid=?", (wxid,))
                self._conn.execute("DELETE FROM alerts WHERE wxid=? AND status='open'", (wxid,))
                self._conn.execute("DELETE FROM pending_batches WHERE wxid=?", (wxid,))
                self._conn.execute("DELETE FROM drafts WHERE wxid=?", (wxid,))
                self._conn.commit()

        run_with_retry(_write)

    def purge_contact(self, wxid: str, purge_timeline_refs: bool = False) -> dict[str, int]:
        """彻底清理单个联系人在全部关联表中的数据，返回各表删除行数。"""
        counts: dict[str, int] = {}

        def _write() -> None:
            with self._lock:
                for tbl, col in (
                    ("contacts", "wxid"),
                    ("messages", "wxid"),
                    ("decisions", "target_wxid"),
                    ("alerts", "wxid"),
                    ("photo_usage", "wxid"),
                    ("pending_batches", "wxid"),
                    ("drafts", "wxid"),
                    ("send_leases", "wxid"),
                    ("guard_exemptions", "wxid"),
                    ("turn_outcomes", "wxid"),
                ):
                    cur = self._conn.execute(f"DELETE FROM {tbl} WHERE {col}=?", (wxid,))
                    counts[tbl] = max(0, int(cur.rowcount or 0))
                if purge_timeline_refs:
                    cur = self._conn.execute("DELETE FROM daily_timeline WHERE source_wxid=?", (wxid,))
                    counts["daily_timeline"] = max(0, int(cur.rowcount or 0))
                for tbl, where_sql, params in (
                    ("social_drops", "wxid=?", (wxid,)),
                    ("ammo_usage", "wxid=?", (wxid,)),
                    ("person_relations", "src_wxid=? OR dst_wxid=?", (wxid, wxid)),
                    ("tone_edits", "wxid=?", (wxid,)),
                ):
                    cur = self._conn.execute(f"DELETE FROM {tbl} WHERE {where_sql}", params)
                    counts[tbl] = max(0, int(cur.rowcount or 0))
                self._conn.commit()

        run_with_retry(_write)
        return counts

    def get_contact(self, wxid: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM contacts WHERE wxid=?", (wxid,)).fetchone()
            return self._unpack_contact(row) if row else None

    def list_contacts_light(self) -> list[dict[str, Any]]:
        """轻量查询联系人（不附带 7 天主动聚合统计，适合只读 ID/名称）。"""
        with self._lock:
            rows = self._conn.execute("SELECT * FROM contacts ORDER BY updated_at DESC").fetchall()
            return [self._unpack_contact(r, with_proactive_count=False) for r in rows]

    def list_contacts(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM contacts ORDER BY updated_at DESC").fetchall()
            since = time.time() - 7 * 86400
            cnt_rows = self._conn.execute(
                "SELECT target_wxid, COUNT(*) AS n FROM decisions WHERE trigger_type='proactive' AND status='ok' AND created_at>=? GROUP BY target_wxid",
                (since,),
            ).fetchall()
            cnt_map = {str(r["target_wxid"]): int(r["n"]) for r in cnt_rows}
            out = []
            for r in rows:
                d = self._unpack_contact(r, with_proactive_count=False)
                d["proactive_sent_7d"] = cnt_map.get(str(d["wxid"]), 0)
                out.append(d)
            return out

    def _unpack_contact(self, row: sqlite3.Row, *, with_proactive_count: bool = True) -> dict[str, Any]:
        d = dict(row)
        d["relation_type"] = normalize_relation_type(d.get("relation_type"))
        for k in ("preferences_json", "signals_json", "hypotheses_json", "open_loops_json"):
            try:
                val = json.loads(d.get(k) or "[]")
                d[k[:-5]] = val if isinstance(val, list) else []
            except (json.JSONDecodeError, TypeError) as exc:
                log.warning("解析联系人 %s 字段 %s 失败：%s", d.get("wxid"), k, exc)
                d[k[:-5]] = []
        d["open_loops"] = _normalize_loops(d["open_loops"])
        try:
            sr = json.loads(d.get("strategy_report_json") or "{}")
            d["strategy_report"] = sr if isinstance(sr, dict) else {}
        except (json.JSONDecodeError, TypeError) as exc:
            log.warning("解析联系人 %s strategy_report 失败：%s", d.get("wxid"), exc)
            d["strategy_report"] = {}
        d["proactive_sent_7d"] = self.proactive_count_last_7d(d["wxid"]) if with_proactive_count else 0
        return d

    # ---------------- 开环事件完整生命周期 ----------------
    def upsert_open_loop(self, wxid: str, item: dict[str, Any]) -> dict[str, Any] | None:
        now = time.time()

        def _write() -> dict[str, Any] | None:
            with self._lock:
                c = self.get_contact(wxid)
                if not c:
                    return None
                loops = list(c.get("open_loops") or [])
                target_id = str(item.get("id") or "").strip()
                ev_name = str(item.get("event") or "").strip()[:60]
                if not ev_name and not target_id:
                    return None
                idx = -1
                for i, lp in enumerate(loops):
                    if (target_id and lp.get("id") == target_id) or (not target_id and ev_name and lp.get("event") == ev_name):
                        idx = i
                        break
                if idx >= 0:
                    existing = dict(loops[idx])
                    # 防重置：除非显式传 status="open"，已完成开环不会被自动补录重新打开
                    new_status = str(item.get("status") or "").strip().lower()
                    if existing.get("done") and item.get("source", "auto") == "auto" and new_status != "open":
                        return existing
                    merged = {
                        **existing,
                        **{k: v for k, v in item.items() if v is not None},
                        "id": existing["id"],
                        "event": ev_name or existing["event"],
                        "updated_at": now,
                    }
                    if new_status == "open":
                        merged["done"] = False
                        merged["status"] = "open"
                        merged["done_at"] = 0.0
                        merged["done_reason"] = ""
                    lp_obj = OpenLoop.from_dict(merged).to_dict()
                    loops[idx] = lp_obj
                else:
                    lp_obj = OpenLoop.from_dict({**item, "event": ev_name, "created_at": now, "updated_at": now}).to_dict()
                    loops.append(lp_obj)
                capped = _cap_loops(loops)
                self._conn.execute(
                    "UPDATE contacts SET open_loops_json=?, updated_at=? WHERE wxid=?",
                    (json.dumps(capped, ensure_ascii=False), now, wxid),
                )
                self._conn.commit()
                return lp_obj

        return run_with_retry(_write)

    def mark_open_loop_done(
        self, wxid: str, loop_id_or_event: str, status: str = "done", reason: str = ""
    ) -> dict[str, Any] | None:
        key = str(loop_id_or_event or "").strip()
        if not key:
            return None
        target_status = status if status in ("open", "done", "expired", "dismissed") else "done"
        now = time.time()

        def _write() -> dict[str, Any] | None:
            with self._lock:
                c = self.get_contact(wxid)
                if not c:
                    return None
                loops = list(c.get("open_loops") or [])
                updated_item: dict[str, Any] | None = None
                for i, lp in enumerate(loops):
                    if lp.get("id") == key or lp.get("event") == key:
                        merged = dict(lp)
                        merged["status"] = target_status
                        merged["done"] = target_status != "open"
                        merged["updated_at"] = now
                        merged["done_at"] = now if target_status != "open" else 0.0
                        merged["done_reason"] = str(reason or "").strip() if target_status != "open" else ""
                        updated_item = OpenLoop.from_dict(merged).to_dict()
                        loops[i] = updated_item
                        break
                if updated_item is None:
                    return None
                self._conn.execute(
                    "UPDATE contacts SET open_loops_json=?, updated_at=? WHERE wxid=?",
                    (json.dumps(_cap_loops(loops), ensure_ascii=False), now, wxid),
                )
                self._conn.commit()
                return updated_item

        return run_with_retry(_write)

    def delete_open_loop(self, wxid: str, loop_id_or_event: str) -> bool:
        key = str(loop_id_or_event or "").strip()
        if not key:
            return False
        now = time.time()

        def _write() -> bool:
            with self._lock:
                c = self.get_contact(wxid)
                if not c:
                    return False
                loops = list(c.get("open_loops") or [])
                kept = [lp for lp in loops if lp.get("id") != key and lp.get("event") != key]
                if len(kept) == len(loops):
                    return False
                self._conn.execute(
                    "UPDATE contacts SET open_loops_json=?, updated_at=? WHERE wxid=?",
                    (json.dumps(kept, ensure_ascii=False), now, wxid),
                )
                self._conn.commit()
                return True

        return run_with_retry(_write)

    def update_watermark(self, wxid: str, seq: int) -> None:
        def _write() -> None:
            with self._lock:
                self._conn.execute(
                    "UPDATE contacts SET watermark_seq=MAX(watermark_seq, ?), updated_at=? WHERE wxid=?",
                    (int(seq), time.time(), wxid),
                )
                self._conn.commit()

        run_with_retry(_write)

    def set_takeover(self, wxid: str, hours: float, reason: str) -> None:
        until = (time.time() + hours * 3600) if hours > 0 else 0.0

        def _write() -> None:
            with self._lock:
                self._conn.execute(
                    "UPDATE contacts SET takeover_until=?, takeover_reason=?, updated_at=? WHERE wxid=?",
                    (until, reason if hours > 0 else "", time.time(), wxid),
                )
                self._conn.commit()

        run_with_retry(_write)

    def mark_stopped(self, wxid: str, stopped: bool, reason: str = "") -> None:
        def _write() -> None:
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

        run_with_retry(_write)

    # ---------------- 误伤豁免列表 ----------------
    def add_guard_exemption(
        self, wxid: str, kind: str, phrase: str = "", msg_id: int = 0, reason: str = ""
    ) -> dict[str, Any]:
        now = time.time()
        clean_kind = str(kind or "refusal").strip().lower()
        if clean_kind not in ("refusal", "invite_meet_relation", "coldness", "rejected_cold"):
            clean_kind = "refusal"
        if clean_kind == "rejected_cold":
            clean_kind = "refusal"
        clean_phrase = str(phrase or "").strip()[:120]

        def _write() -> dict[str, Any]:
            with self._lock:
                cur = self._conn.execute(
                    "INSERT INTO guard_exemptions(wxid,kind,phrase,msg_id,reason,created_at) VALUES(?,?,?,?,?,?)",
                    (wxid, clean_kind, clean_phrase, int(msg_id or 0), str(reason or "").strip()[:200], now),
                )
                self._conn.commit()
                return {
                    "id": int(cur.lastrowid or 0),
                    "wxid": wxid,
                    "kind": clean_kind,
                    "phrase": clean_phrase,
                    "msg_id": int(msg_id or 0),
                    "reason": str(reason or "").strip()[:200],
                    "created_at": now,
                }

        return run_with_retry(_write)

    def get_guard_exemptions(self, wxid: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM guard_exemptions WHERE wxid=? ORDER BY id DESC LIMIT 100", (wxid,)
            ).fetchall()
            return [dict(r) for r in rows]

    def delete_guard_exemption(self, exemption_id: int) -> bool:
        def _write() -> bool:
            with self._lock:
                cur = self._conn.execute("DELETE FROM guard_exemptions WHERE id=?", (int(exemption_id),))
                self._conn.commit()
                return bool(cur.rowcount and cur.rowcount > 0)

        return run_with_retry(_write)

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

        def _write() -> None:
            now = time.time()
            with self._lock:
                c = self.get_contact(wxid)
                if not c:
                    return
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
                        changed.append(f"信号:{s.get('polarity', 'neutral')}")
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
                h_score = max(
                    0,
                    min(
                        100,
                        _safe_int(
                            patch.get("heat_score") if patch.get("heat_score") is not None else c.get("heat_score", 50),
                            int(c.get("heat_score", 50)),
                        ),
                    ),
                )

                loops = list(c.get("open_loops") or [])
                # 支持 LLM 自动结项（防漏结）
                for done_ref in patch.get("complete_open_loops") or []:
                    ref_id = str(done_ref.get("id") or done_ref.get("event") or "").strip() if isinstance(done_ref, dict) else str(done_ref or "").strip()
                    ref_reason = str(done_ref.get("reason") or "对话中已跟进完成").strip() if isinstance(done_ref, dict) else "对话中已跟进完成"
                    if not ref_id:
                        continue
                    for i, lp in enumerate(loops):
                        if lp.get("id") == ref_id or lp.get("event") == ref_id:
                            if not lp.get("done"):
                                updated_lp = OpenLoop.from_dict({
                                    **lp,
                                    "status": "done",
                                    "done": True,
                                    "done_at": now,
                                    "done_reason": ref_reason[:80],
                                    "updated_at": now,
                                }).to_dict()
                                loops[i] = updated_lp
                                changed.append(f"结项:{updated_lp['event'][:12]}")
                            break

                for lp in patch.get("add_open_loops") or []:
                    if not isinstance(lp, dict) or not str(lp.get("event") or "").strip():
                        continue
                    ev = str(lp["event"]).strip()[:60]
                    # 防重置：同名已结项开环不会被模型重复添加重新打开
                    existing_idx = next((i for i, x in enumerate(loops) if x.get("event") == ev), -1)
                    if existing_idx >= 0 and loops[existing_idx].get("done"):
                        continue
                    if existing_idx >= 0:
                        merged = {
                            **loops[existing_idx],
                            "due_date": str(lp.get("due_date") or loops[existing_idx].get("due_date") or "").strip()[:16],
                            "hook": str(lp.get("hook") or loops[existing_idx].get("hook") or "").strip()[:50],
                            "updated_at": now,
                        }
                        loops[existing_idx] = OpenLoop.from_dict(merged).to_dict()
                    else:
                        loops.append(
                            OpenLoop.from_dict({
                                "event": ev,
                                "due_date": str(lp.get("due_date") or "").strip()[:16],
                                "hook": str(lp.get("hook") or "").strip()[:50],
                                "status": "open",
                                "done": False,
                                "source": "auto",
                                "created_at": now,
                                "updated_at": now,
                            }).to_dict()
                        )
                        changed.append(f"开环:{ev[:12]}")
                loops = _cap_loops(loops)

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
                        now,
                        wxid,
                    ),
                )
                self._conn.commit()

        run_with_retry(_write)
        return changed

    def get_advisor_overview(self) -> list[dict[str, Any]]:
        out = []
        for c in self.list_contacts():
            pos = sum(1 for s in c["signals"] if s.get("polarity") == "positive")
            neg = sum(1 for s in c["signals"] if s.get("polarity") == "negative")
            out.append({
                "label": c["label"],
                "wxid": c["wxid"],
                "relation_type": c.get("relation_type", "dating"),
                "zone": c["zone"],
                "tier": c["tier"],
                "stage": c["stage"],
                "pursuit_stage": c.get("pursuit_stage", "icebreak"),
                "heat_score": int(c.get("heat_score", 50)),
                "expectation_adopted": bool(c.get("expectation_adopted", 1)),
                "open_loops_count": len([x for x in (c.get("open_loops") or []) if not x.get("done")]),
                "goal_expectation": c.get("goal_expectation", ""),
                "allow_proactive": bool(c.get("allow_proactive", 1)),
                "proactive_7d": f"{c.get('proactive_sent_7d', 0)}/{c.get('weekly_proactive_max', 2)}",
                "inbound_total": c["inbound_total"],
                "outbound_total": c["outbound_twin_total"] + c["outbound_owner_total"],
                "positive_signals": pos,
                "negative_signals": neg,
                "unanswered_proactive": c["unanswered_proactive"],
                "stopped": bool(c["stopped"]),
                "assessment": (c["assessment"] or "")[:80],
            })
        return out
