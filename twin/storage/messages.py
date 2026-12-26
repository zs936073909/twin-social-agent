"""消息记录、持久化 pending/draft 队列、跨进程发送租约与效果反馈仓储。"""
from __future__ import annotations

import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from typing import Any

from twin.models import DraftRecord, PendingBatch
from twin.storage.schema import run_with_retry

log = logging.getLogger("twin.storage.messages")


class MessagesMixin:
    _conn: sqlite3.Connection
    _lock: threading.RLock
    _seq_gen: int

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
        is_recalled: bool = False,
        quote_summary: str = "",
        media_meta: dict[str, Any] | None = None,
    ) -> bool:
        ts = float(created_at or time.time())
        meta_json = json.dumps(media_meta or {}, ensure_ascii=False)

        def _write() -> bool:
            with self._lock:
                s_seq = int(sort_seq)
                l_id = int(local_id)
                if s_seq == 0 and l_id == 0:
                    self._seq_gen += 1
                    s_seq = self._seq_gen
                cur = self._conn.execute(
                    """INSERT OR IGNORE INTO messages(
                        wxid,local_id,sort_seq,direction,msg_type,content,media_path,
                        is_history,is_recalled,quote_summary,media_meta_json,created_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        wxid, l_id, s_seq, direction, msg_type, content, media_path,
                        1 if is_history else 0, 1 if is_recalled else 0,
                        str(quote_summary or "")[:300], meta_json, ts,
                    ),
                )
                inserted = bool(cur.rowcount and cur.rowcount > 0)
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

        return run_with_retry(_write)

    def mark_message_recalled(self, wxid: str, *, new_msg_id: int = 0, local_id: int = 0, sort_seq: int = 0, content: str = "[消息已撤回]") -> bool:
        """原位覆盖标记已撤回消息，防止撤回前的敏感原话继续留在上下文中喂给模型。"""
        def _write() -> bool:
            with self._lock:
                cur = None
                if new_msg_id:
                    cur = self._conn.execute(
                        "UPDATE messages SET is_recalled=1, msg_type='系统消息', content=? WHERE wxid=? AND local_id=?",
                        (content, wxid, int(new_msg_id)),
                    )
                elif sort_seq or local_id:
                    cur = self._conn.execute(
                        "UPDATE messages SET is_recalled=1, msg_type='系统消息', content=? WHERE wxid=? AND sort_seq=? AND local_id=?",
                        (content, wxid, int(sort_seq), int(local_id)),
                    )
                else:
                    # 退化：标记该联系人最近一条非撤回入站消息
                    row = self._conn.execute(
                        "SELECT id FROM messages WHERE wxid=? AND direction='in' AND is_recalled=0 ORDER BY created_at DESC, id DESC LIMIT 1",
                        (wxid,),
                    ).fetchone()
                    if row:
                        cur = self._conn.execute(
                            "UPDATE messages SET is_recalled=1, msg_type='系统消息', content=? WHERE id=?",
                            (content, int(row["id"])),
                        )
                self._conn.commit()
                return bool(cur and cur.rowcount and cur.rowcount > 0)

        return run_with_retry(_write)

    def record_inbound_and_enqueue(
        self,
        wxid: str,
        label: str,
        seq: int,
        msg_row: dict[str, Any],
        wait_s: float,
        cap_s: float,
        should_enqueue: bool,
    ) -> dict[str, Any]:
        """单事务原子写入入站消息、推进水位并入队防抖批次（避免重启丢消息）。"""
        now = time.time()
        ts = float(msg_row.get("created_at") or now)
        mtype = str(msg_row.get("msg_type") or "文本")
        content = str(msg_row.get("content") or "")
        l_id = int(msg_row.get("local_id") or 0)
        quote_summary = str(msg_row.get("quote_summary") or "")[:300]
        meta_json = json.dumps(msg_row.get("media_meta") or {}, ensure_ascii=False)

        def _write() -> dict[str, Any]:
            with self._lock:
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    self._conn.execute(
                        "UPDATE contacts SET watermark_seq=MAX(watermark_seq, ?), updated_at=? WHERE wxid=?",
                        (int(seq), now, wxid),
                    )
                    cur = self._conn.execute(
                        """INSERT OR IGNORE INTO messages(
                            wxid,local_id,sort_seq,direction,msg_type,content,media_path,
                            is_history,is_recalled,quote_summary,media_meta_json,created_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            wxid, l_id, int(seq), "in", mtype, content, "",
                            0, 0, quote_summary, meta_json, ts,
                        ),
                    )
                    inserted = bool(cur.rowcount and cur.rowcount > 0)
                    msg_id = int(cur.lastrowid or 0) if inserted else 0
                    if inserted:
                        self._conn.execute(
                            """UPDATE contacts SET
                                inbound_total=inbound_total+1,
                                last_inbound_at=MAX(last_inbound_at, ?),
                                unanswered_proactive=0,
                                updated_at=?
                               WHERE wxid=?""",
                            (ts, now, wxid),
                        )
                    queued = False
                    if inserted and should_enqueue:
                        entry = {
                            "msg_type": mtype,
                            "content": content,
                            "quote_summary": quote_summary,
                            "sort_seq": int(seq),
                            "local_id": l_id,
                            "msg_id": msg_id,
                            "created_at": ts,
                        }
                        prow = self._conn.execute(
                            "SELECT * FROM pending_batches WHERE wxid=?", (wxid,)
                        ).fetchone()
                        if prow is None:
                            self._conn.execute(
                                """INSERT INTO pending_batches(
                                    wxid,label,first_at,due_at,messages_json,max_seq,status,updated_at
                                ) VALUES(?,?,?,?,?,?, 'waiting', ?)""",
                                (wxid, label, now, now + wait_s, json.dumps([entry], ensure_ascii=False), int(seq), now),
                            )
                        else:
                            try:
                                msgs = json.loads(prow["messages_json"] or "[]")
                                if not isinstance(msgs, list):
                                    msgs = []
                            except (json.JSONDecodeError, TypeError):
                                msgs = []
                            msgs.append(entry)
                            msgs = msgs[-40:]
                            first_at = float(prow["first_at"])
                            old_due = float(prow["due_at"])
                            new_due = min(first_at + cap_s, max(old_due, now + min(25.0, wait_s * 0.35)))
                            new_max = max(int(prow["max_seq"] or 0), int(seq))
                            self._conn.execute(
                                """UPDATE pending_batches SET
                                    label=?, due_at=?, messages_json=?, max_seq=?, status='waiting', updated_at=?
                                   WHERE wxid=?""",
                                (label, new_due, json.dumps(msgs, ensure_ascii=False), new_max, now, wxid),
                            )
                        queued = True
                    self._conn.commit()
                    return {"inserted": inserted, "queued": queued, "msg_id": msg_id}
                except BaseException:
                    self._conn.rollback()
                    raise

        return run_with_retry(_write)

    def bump_unanswered_proactive(self, wxid: str) -> None:
        def _write() -> None:
            with self._lock:
                self._conn.execute(
                    "UPDATE contacts SET unanswered_proactive=unanswered_proactive+1, updated_at=? WHERE wxid=?",
                    (time.time(), wxid),
                )
                self._conn.commit()

        run_with_retry(_write)

    def get_thread_messages(self, wxid: str, limit: int = 36) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM messages WHERE wxid=? ORDER BY created_at DESC, id DESC LIMIT ?",
                (wxid, int(limit)),
            ).fetchall()
        out = [self._unpack_message(r) for r in rows]
        out.reverse()
        return out

    def get_recent_messages_by_contacts(self, wxids: list[str], limit_per_contact: int = 80) -> dict[str, list[dict[str, Any]]]:
        """批量窗口查询每个联系人的最近 N 条消息，消除 get_enriched_contacts() 的 N+1。"""
        clean_ids = [w for w in wxids if w]
        if not clean_ids:
            return {}
        placeholders = ",".join("?" for _ in clean_ids)
        sql = f"""
            SELECT * FROM (
                SELECT *, ROW_NUMBER() OVER (PARTITION BY wxid ORDER BY created_at DESC, id DESC) AS _rn
                FROM messages
                WHERE wxid IN ({placeholders})
            ) WHERE _rn <= ?
            ORDER BY wxid, created_at ASC, id ASC
        """
        with self._lock:
            rows = self._conn.execute(sql, (*clean_ids, int(limit_per_contact))).fetchall()
        grouped: dict[str, list[dict[str, Any]]] = {w: [] for w in clean_ids}
        for r in rows:
            d = self._unpack_message(r)
            d.pop("_rn", None)
            grouped.setdefault(str(d["wxid"]), []).append(d)
        return grouped

    @staticmethod
    def _unpack_message(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        try:
            mm = json.loads(d.get("media_meta_json") or "{}")
            d["media_meta"] = mm if isinstance(mm, dict) else {}
        except (json.JSONDecodeError, TypeError):
            d["media_meta"] = {}
        d["is_recalled"] = bool(d.get("is_recalled", 0))
        return d

    # ---------------- 持久化 Pending 队列 ----------------
    def save_pending_batch(self, batch: dict[str, Any] | PendingBatch) -> None:
        data = batch.to_dict() if isinstance(batch, PendingBatch) else PendingBatch.from_dict(batch).to_dict()
        now = time.time()

        def _write() -> None:
            with self._lock:
                self._conn.execute(
                    """INSERT OR REPLACE INTO pending_batches(
                        wxid,label,first_at,due_at,messages_json,max_seq,status,updated_at
                    ) VALUES(?,?,?,?,?,?,?,?)""",
                    (
                        data["wxid"], data["label"], float(data["first_at"]), float(data["due_at"]),
                        json.dumps(data["messages"], ensure_ascii=False), int(data["max_seq"]),
                        str(data["status"] or "waiting"), now,
                    ),
                )
                self._conn.commit()

        run_with_retry(_write)

    def load_pending_batches(self, recover_processing: bool = True) -> list[dict[str, Any]]:
        def _op() -> list[dict[str, Any]]:
            with self._lock:
                if recover_processing:
                    self._conn.execute(
                        "UPDATE pending_batches SET status='waiting', updated_at=? WHERE status='processing'",
                        (time.time(),),
                    )
                    self._conn.commit()
                rows = self._conn.execute("SELECT * FROM pending_batches ORDER BY due_at ASC").fetchall()
                out: list[dict[str, Any]] = []
                for r in rows:
                    try:
                        msgs = json.loads(r["messages_json"] or "[]")
                    except (json.JSONDecodeError, TypeError):
                        msgs = []
                    out.append({
                        "wxid": r["wxid"],
                        "label": r["label"],
                        "first_at": float(r["first_at"]),
                        "due_at": float(r["due_at"]),
                        "messages": msgs if isinstance(msgs, list) else [],
                        "max_seq": int(r["max_seq"] or 0),
                        "status": str(r["status"] or "waiting"),
                    })
                return out

        return run_with_retry(_op)

    def mark_batch_processing(self, wxid: str) -> None:
        def _write() -> None:
            with self._lock:
                self._conn.execute(
                    "UPDATE pending_batches SET status='processing', updated_at=? WHERE wxid=?",
                    (time.time(), wxid),
                )
                self._conn.commit()

        run_with_retry(_write)

    def complete_pending_batch(self, wxid: str, max_seq: int = 0) -> None:
        """仅当没有更新的入站消息追加进该批次时才删除。"""
        def _write() -> None:
            with self._lock:
                if max_seq > 0:
                    self._conn.execute(
                        "DELETE FROM pending_batches WHERE wxid=? AND max_seq <= ?",
                        (wxid, int(max_seq)),
                    )
                else:
                    self._conn.execute("DELETE FROM pending_batches WHERE wxid=?", (wxid,))
                self._conn.commit()

        run_with_retry(_write)

    def requeue_pending_batch(self, wxid: str, due_at: float) -> None:
        def _write() -> None:
            with self._lock:
                self._conn.execute(
                    "UPDATE pending_batches SET status='waiting', due_at=?, updated_at=? WHERE wxid=?",
                    (float(due_at), time.time(), wxid),
                )
                self._conn.commit()

        run_with_retry(_write)

    # ---------------- 持久化草稿 ----------------
    def save_draft(self, wxid: str, draft: dict[str, Any] | DraftRecord) -> dict[str, Any]:
        rec = draft.to_dict() if isinstance(draft, DraftRecord) else DraftRecord.from_dict({**draft, "wxid": wxid}).to_dict()
        now = time.time()
        if not rec.get("draft_id"):
            rec["draft_id"] = f"dr_{int(now * 1000)}_{secrets.token_hex(3)}"
        if not rec.get("created_at"):
            rec["created_at"] = now
        rec["updated_at"] = now

        def _write() -> None:
            with self._lock:
                self._conn.execute(
                    """INSERT OR REPLACE INTO drafts(wxid,draft_id,payload_json,status,created_at,updated_at)
                       VALUES(?,?,?,?,?,?)""",
                    (
                        wxid, rec["draft_id"], json.dumps(rec, ensure_ascii=False),
                        str(rec.get("status") or "pending"), float(rec["created_at"]), now,
                    ),
                )
                self._conn.commit()

        run_with_retry(_write)
        return rec

    def load_drafts(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM drafts WHERE status='pending' ORDER BY updated_at DESC").fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            try:
                payload = json.loads(r["payload_json"] or "{}")
                if isinstance(payload, dict):
                    payload.setdefault("wxid", r["wxid"])
                    payload.setdefault("draft_id", r["draft_id"])
                    out[str(r["wxid"])] = payload
            except (json.JSONDecodeError, TypeError) as exc:
                log.warning("加载草稿 %s 失败：%s", r["wxid"], exc)
        return out

    def delete_draft(self, wxid: str) -> None:
        def _write() -> None:
            with self._lock:
                self._conn.execute("DELETE FROM drafts WHERE wxid=?", (wxid,))
                self._conn.commit()

        run_with_retry(_write)

    # ---------------- 跨进程发送租约（防 Panel 与 MCP 并发重发） ----------------
    def try_acquire_send_lease(self, wxid: str, owner_pid: int | None = None, ttl_s: float = 30.0) -> str | None:
        now = time.time()
        pid = int(owner_pid if owner_pid is not None else os.getpid())
        token = secrets.token_hex(12)

        def _write() -> str | None:
            with self._lock:
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    row = self._conn.execute(
                        "SELECT lease_token, expires_at FROM send_leases WHERE wxid=?", (wxid,)
                    ).fetchone()
                    if row is not None and float(row["expires_at"]) > now:
                        self._conn.rollback()
                        return None
                    self._conn.execute(
                        "INSERT OR REPLACE INTO send_leases(wxid,lease_token,owner_pid,expires_at) VALUES(?,?,?,?)",
                        (wxid, token, pid, now + max(1.0, float(ttl_s))),
                    )
                    self._conn.commit()
                    return token
                except BaseException:
                    self._conn.rollback()
                    raise

        return run_with_retry(_write)

    def release_send_lease(self, wxid: str, lease_token: str) -> None:
        if not lease_token:
            return

        def _write() -> None:
            with self._lock:
                self._conn.execute(
                    "DELETE FROM send_leases WHERE wxid=? AND lease_token=?", (wxid, lease_token)
                )
                self._conn.commit()

        run_with_retry(_write)

    # ---------------- 效果反馈闭环（turn_outcomes） ----------------
    def record_turn_outcome(
        self,
        *,
        wxid: str,
        decision_id: int = 0,
        direction: str = "out_twin",
        trigger_type: str = "inbound_batch",
        strategy: str = "",
        model_used: str = "",
        tactics: list[str] | None = None,
        relation_type: str = "dating",
        sent_msg_id: int = 0,
        sent_ts: float | None = None,
        heat_before: int = 50,
    ) -> int:
        now = time.time()
        ts = float(sent_ts or now)

        def _write() -> int:
            with self._lock:
                cur = self._conn.execute(
                    """INSERT INTO turn_outcomes(
                        decision_id,wxid,direction,trigger_type,strategy,model_used,tactics_json,
                        relation_type,sent_msg_id,sent_ts,heat_before,replied,created_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,0,?)""",
                    (
                        int(decision_id), wxid, direction, trigger_type, strategy[:80],
                        model_used[:120], json.dumps(list(tactics or []), ensure_ascii=False),
                        relation_type or "dating", int(sent_msg_id), ts, int(heat_before), now,
                    ),
                )
                self._conn.commit()
                return int(cur.lastrowid or 0)

        return run_with_retry(_write)

    def backfill_turn_outcome_reply(
        self, wxid: str, inbound_msg_id: int, inbound_ts: float, content: str, tone: str = "neutral"
    ) -> bool:
        """把最新一条对方回复回填到最近一条尚未得到回复的我方发送记录上。"""
        def _write() -> bool:
            with self._lock:
                row = self._conn.execute(
                    """SELECT id, sent_ts FROM turn_outcomes
                        WHERE wxid=? AND replied=0 AND sent_ts <= ?
                        ORDER BY sent_ts DESC, id DESC LIMIT 1""",
                    (wxid, float(inbound_ts)),
                ).fetchone()
                if not row:
                    return False
                latency = max(0.0, float(inbound_ts) - float(row["sent_ts"]))
                if latency > 7 * 86400:
                    return False
                self._conn.execute(
                    """UPDATE turn_outcomes SET
                        replied=1, reply_latency_s=?, reply_tone=?, reply_msg_id=?, reply_ts=?
                       WHERE id=?""",
                    (latency, str(tone or "neutral"), int(inbound_msg_id), float(inbound_ts), int(row["id"])),
                )
                self._conn.commit()
                return True

        return run_with_retry(_write)

    def backfill_turn_outcome_heat(self, wxid: str, heat_after: int) -> None:
        def _write() -> None:
            with self._lock:
                row = self._conn.execute(
                    "SELECT id FROM turn_outcomes WHERE wxid=? AND heat_after IS NULL ORDER BY id DESC LIMIT 1",
                    (wxid,),
                ).fetchone()
                if row:
                    self._conn.execute(
                        "UPDATE turn_outcomes SET heat_after=? WHERE id=?", (int(heat_after), int(row["id"]))
                    )
                    self._conn.commit()

        run_with_retry(_write)

    def get_feedback_metrics(self, days: int = 30, wxid: str = "") -> dict[str, Any]:
        since = time.time() - max(1, int(days)) * 86400
        with self._lock:
            if wxid:
                rows = self._conn.execute(
                    "SELECT * FROM turn_outcomes WHERE sent_ts >= ? AND wxid=? ORDER BY sent_ts DESC LIMIT 300",
                    (since, wxid),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM turn_outcomes WHERE sent_ts >= ? ORDER BY sent_ts DESC LIMIT 300",
                    (since,),
                ).fetchall()

        records = [dict(r) for r in rows]
        total = len(records)
        replied = [r for r in records if r["replied"]]
        latencies = [float(r["reply_latency_s"]) for r in replied if r.get("reply_latency_s") is not None]
        warm = sum(1 for r in replied if r.get("reply_tone") == "warm")
        cold = sum(1 for r in replied if r.get("reply_tone") == "cold")
        heat_deltas = [
            int(r["heat_after"]) - int(r["heat_before"])
            for r in records
            if r.get("heat_after") is not None and r.get("heat_before") is not None
        ]

        def _group(field: str) -> list[dict[str, Any]]:
            buckets: dict[str, list[dict[str, Any]]] = {}
            for r in records:
                k = str(r.get(field) or "未标注")
                buckets.setdefault(k, []).append(r)
            res = []
            for k, items in buckets.items():
                rep = [x for x in items if x["replied"]]
                lats = [float(x["reply_latency_s"]) for x in rep if x.get("reply_latency_s") is not None]
                deltas = [
                    int(x["heat_after"]) - int(x["heat_before"])
                    for x in items
                    if x.get("heat_after") is not None and x.get("heat_before") is not None
                ]
                res.append({
                    "key": k,
                    "sent": len(items),
                    "replied": len(rep),
                    "reply_rate": round(len(rep) / max(1, len(items)), 3),
                    "avg_latency_min": round((sum(lats) / len(lats)) / 60.0, 1) if lats else None,
                    "warm_rate": round(sum(1 for x in rep if x.get("reply_tone") == "warm") / max(1, len(rep)), 3),
                    "avg_heat_delta": round(sum(deltas) / len(deltas), 2) if deltas else None,
                })
            res.sort(key=lambda x: (x["sent"], x["reply_rate"]), reverse=True)
            return res

        return {
            "days": int(days),
            "wxid": wxid,
            "total_sent": total,
            "total_replied": len(replied),
            "reply_rate": round(len(replied) / max(1, total), 3) if total else 0.0,
            "avg_latency_min": round((sum(latencies) / len(latencies)) / 60.0, 1) if latencies else None,
            "warm_replies": warm,
            "cold_replies": cold,
            "avg_heat_delta": round(sum(heat_deltas) / len(heat_deltas), 2) if heat_deltas else None,
            "by_strategy": _group("strategy"),
            "by_model": _group("model_used"),
            "by_relation": _group("relation_type"),
            "recent": records[:30],
        }
