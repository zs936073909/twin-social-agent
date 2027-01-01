"""常驻核心引擎 v3：
- 持久化 pending_batches 与 drafts（重启不丢消息、不丢待审草稿）；
- 进程内 _inflight + 跨进程 send_leases 双重互斥锁（确认发送/MCP/定时器均无法并发重发）；
- 发送失败回滚 _recent_twin_texts，杜绝误伤本人手动接管；
- 支持撤回消息原位覆盖、引用摘要、豁免白名单误伤撤销、关系模板、效果反馈闭环与出站脱敏。
"""
from __future__ import annotations

import logging
import random
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from twin.advisor import (
    build_facts_extract_prompt,
    build_high_dim_contact_prompt,
    build_onboard_prompt,
    build_portfolio_strategy_prompt,
    build_review_prompt,
    build_turn_prompt,
    count_decisions_in_turn,
)
from twin.analytics import classify_message_tone, compute_contact_telemetry
from twin.guards import (
    can_auto_proactive,
    check_cross_contact_leak,
    detect_hard_refusal,
    detect_invite_meet_relation,
    detect_sustained_coldness,
    sanitize_and_cap_replies,
    text_redundancy,
)
from twin.kb import KnowledgeBase
from twin.llm import LLMClient, LLMExhaustedError
from twin.media import MediaManager
from twin.models import PendingBatch, normalize_relation_type
from twin.store import Store
from twin.style import extract_from_wechat_db, load_style
from twin.turn_pipeline import validate_model_plan
from twin.wx_parser import parse_rich_message

log = logging.getLogger("twin.engine")


def _clean_wx_content(content: str, mtype: str) -> str:
    parsed = parse_rich_message(content, mtype)
    return str(parsed.get("text") or f"[{mtype}]")


class TwinEngine:
    def __init__(
        self,
        cfg,
        store: Store,
        transport,
        llm: LLMClient | None = None,
        kb: KnowledgeBase | None = None,
        media: MediaManager | None = None,
        require_llm_gate: bool = True,
    ):
        self.cfg = cfg
        self.store = store
        self.transport = transport
        self.llm = llm or LLMClient(cfg, store=store)
        self.media = media or MediaManager(cfg, store)
        self.kb = kb or KnowledgeBase()
        wl = {c["wxid"] for c in store.list_contacts_light()}
        self.style = load_style(getattr(transport, "db", None), whitelist_wxids=wl)
        self.pending: dict[str, PendingBatch] = {}
        self.drafts: dict[str, dict[str, Any]] = {}
        self._inflight: set[str] = set()
        self._recent_twin_texts: dict[str, list[tuple[float, str]]] = {}
        self._lock = threading.RLock()
        self._stop_evt = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self.last_ui_heartbeat: float = time.time()
        self.ui_ever_connected: bool = False
        self.photo_gen_status: dict[str, Any] = {"running": False, "step": "", "done": 0, "total": 0}
        self.enforce_setup_gate: bool = True
        self.require_llm_gate: bool = require_llm_gate
        self._restore_persistent_queues()

    def _restore_persistent_queues(self) -> None:
        with self._lock:
            for item in self.store.load_pending_batches(recover_processing=True):
                pb = PendingBatch.from_dict(item)
                if pb.wxid:
                    self.pending[pb.wxid] = pb
            self.drafts = dict(self.store.load_drafts())

    def boot_probe_untested_async(self) -> None:
        def _run() -> None:
            try:
                res = self.llm.probe_all(only_untested_or_failed=True)
                if res:
                    ok_n = sum(1 for r in res if r.get("ok"))
                    log.info("启动自动真连通检测完成：%d/%d 个渠道已接通", ok_n, len(res))
            except Exception as e:  # noqa: BLE001
                log.warning("启动自动探活异常: %s", e)

        threading.Thread(target=_run, name="llm-boot-probe", daemon=True).start()

    def check_ready_to_chat(self, photos: list[dict[str, Any]] | None = None) -> tuple[bool, dict[str, Any]]:
        min_p = int(self.cfg.get("image", "min_photos_to_start", 1))
        rd = self.store.get_readiness(min_photos=min_p, require_llm=self.require_llm_gate, photos=photos)
        if not self.enforce_setup_gate:
            rd["ready"] = True
        return bool(rd["ready"]), rd

    def rescan_style(self) -> dict[str, Any]:
        """重新抽取说话指纹：严格限定在白名单联系人会话内，绝不扫描无关私聊。"""
        wl = {c["wxid"] for c in self.store.list_contacts_light()}
        new_style = extract_from_wechat_db(self.transport.db, whitelist_wxids=wl) if hasattr(self.transport, "db") else load_style(whitelist_wxids=wl)
        with self._lock:
            self.style = new_style
        return new_style

    def inflight_list(self) -> list[str]:
        with self._lock:
            return list(self._inflight)

    def pending_summary(self) -> dict[str, dict[str, Any]]:
        now = time.time()
        with self._lock:
            return {
                k: {"count": len(pb.messages), "due_in": pb.due_at - now}
                for k, pb in self.pending.items()
            }

    def desk_snapshot(self, cur_wxid: str = "") -> dict[str, Any]:
        """回复台快照：只带对话所需的最小字段，供 /api/desk 高频轮询。

        与 state_snapshot 的差别：不读遥测/知识库/供应商等重数据，只返回
        联系人摘要、当前联系人最近 40 条线程、当前草稿与待回计数。
        """
        now = time.time()
        contacts = self.store.list_contacts()
        items: list[dict[str, Any]] = []
        for c in contacts:
            wxid = str(c["wxid"])
            tail = self.store.get_thread_messages(wxid, limit=1)
            last = tail[-1] if tail else None
            label = str(c.get("label") or c.get("nickname") or wxid)
            last_text = ""
            if last:
                last_text = str(last.get("content") or "").strip() or f"[{last.get('msg_type') or '消息'}]"
            items.append({
                "wxid": wxid,
                "label": label,
                "nickname": str(c.get("nickname") or ""),
                "initial": label[:1] or "?",
                "stopped": bool(c.get("stopped")),
                "last_text": last_text[:60],
                "last_time": float(last.get("created_at") or 0) if last else 0.0,
                "last_direction": str(last.get("direction") or "") if last else "",
            })
        items.sort(key=lambda x: float(x["last_time"] or 0), reverse=True)
        wxid = cur_wxid or (items[0]["wxid"] if items else "")

        pend = self.pending_summary()
        for it in items:
            p = pend.get(it["wxid"]) or {}
            it["pending_count"] = int(p.get("count") or 0)

        thread: list[dict[str, Any]] = []
        if wxid:
            for m in self.store.get_thread_messages(wxid, limit=40):
                thread.append({
                    "id": int(m.get("id") or 0),
                    "direction": str(m.get("direction") or ""),
                    "content": str(m.get("content") or ""),
                    "msg_type": str(m.get("msg_type") or "文本"),
                    "created_at": float(m.get("created_at") or 0),
                    "is_recalled": bool(m.get("is_recalled")),
                })

        draft_raw = self.drafts.get(wxid) if wxid else None
        draft = None
        if draft_raw:
            draft = {
                "draft_id": str(draft_raw.get("draft_id") or ""),
                "wxid": str(draft_raw.get("wxid") or wxid),
                "text": str(draft_raw.get("text") or ""),
                "replies": list(draft_raw.get("replies") or []),
                "kind": str(draft_raw.get("kind") or "reply"),
                "is_proactive": bool(draft_raw.get("is_proactive")),
                "photo_action": str(draft_raw.get("photo_action") or "none"),
                "instruction": str(draft_raw.get("instruction") or ""),
                "created_at": float(draft_raw.get("created_at") or 0),
            }

        metrics = self.store.get_metrics()
        return {
            "now": now,
            "mode": self.store.mode,
            "wechat_live": bool(getattr(self.transport, "self_wxid", "")),
            "self_nickname": str(getattr(self.transport, "self_nickname", "") or ""),
            "inbound_total": int(metrics.get("inbound_messages") or 0),
            "pending": pend.get(wxid) if wxid else None,
            "contacts": items,
            "wxid": wxid,
            "thread": thread,
            "draft": draft,
            "busy": wxid in self._inflight if wxid else False,
        }

    def state_snapshot(self, cur_wxid: str = "") -> dict[str, Any]:
        """构建控制台状态快照（消除 N+1 与外部偷窥 _lock）。"""
        now = time.time()
        contacts = self.get_enriched_contacts()
        wxid = cur_wxid or (contacts[0]["wxid"] if contacts else "")
        real_catalog = self.store.list_real_catalog()
        _, readiness = self.check_ready_to_chat(photos=real_catalog)
        today_str = time.strftime("%Y-%m-%d")
        contact_leak_walls: list[dict[str, Any]] = []
        if wxid:
            name_map = {str(c["wxid"]): str(c.get("label") or c["wxid"]) for c in contacts}
            for r in self.store.list_person_relations(wxid):
                if not r.get("do_not_leak"):
                    continue
                other_id = str(r["dst_wxid"]) if str(r["src_wxid"]) == wxid else str(r["src_wxid"])
                contact_leak_walls.append({
                    "id": r["id"],
                    "other_wxid": other_id,
                    "other_label": name_map.get(other_id, other_id),
                    "note": r.get("note", ""),
                })
        return {
            "now": now,
            "self_nickname": getattr(self.transport, "self_nickname", ""),
            "readiness": readiness,
            "mode": self.store.mode,
            "drafts": self.drafts_view(),
            "auto_enabled": self.store.auto_enabled and readiness["ready"],
            "exit_on_window_close": self.store.exit_on_window_close,
            "photo_gen_status": self.photo_gen_status,
            "inflight": self.inflight_list(),
            "metrics": self.store.get_metrics(),
            "alerts": self.store.list_alerts("open"),
            "contacts": contacts,
            "contact_leak_walls": contact_leak_walls,
            "global_strategy": self.store.get_global_strategy_report(),
            "live_tuning": self.store.get_live_tuning(),
            "pending": self.pending_summary(),
            "thread": self.store.get_thread_messages(wxid, limit=50) if wxid else [],
            "decisions": self.store.list_decisions(limit=20),
            "owner_profile": self.store.get_owner_profile(),
            "photo_policy": self.store.get_photo_policy(),
            "privacy_config": self.store.get_privacy_redaction_config(),
            "today_timeline": self.store.list_today_timeline(today_str),
            "style": self.style,
            "facts": self.store.read_facts(),
            "real_catalog": real_catalog,
            "kb_summary": self.kb.summary(),
            "kb_backend": self.kb.backend,
            "llm_providers": self.store.list_llm_providers(mask_key=True),
            "llm_pool": self.store.llm_pool_summary(),
            "llm_usage_today": self.store.llm_usage_summary(days=1),
            "llm_usage_7d": self.store.llm_usage_summary(days=7),
        }

    # ---------------- 动态添加联系人并一键生成专属画像与主动策略 ----------------
    def add_and_analyze_contact(
        self,
        label_or_wxid: str,
        goal_expectation: str = "自然日常相处，看互动反馈决定深浅",
        background: str = "",
        run_llm_analysis: bool = True,
        relation_type: str = "dating",
    ) -> dict[str, Any]:
        if label_or_wxid.startswith("wxid_"):
            nick = ""
            if hasattr(self.transport, "db"):
                nick = self.transport.db.get_nickname(label_or_wxid) or ""
            resolved = {
                "wxid": label_or_wxid,
                "nickname": nick,
                "remark": "",
                "display_label": nick or label_or_wxid,
            }
        else:
            resolved = self.transport.resolve_contact(label_or_wxid)
        if not resolved:
            return {"ok": False, "error": f"在微信通讯录中未找到唯一私聊联系人：{label_or_wxid}"}

        wxid = resolved["wxid"]
        recent = self.transport.fetch_recent(wxid, limit=int(self.cfg.get("advisor", "onboard_history", 400)))
        latest_seq = int(recent[-1]["sort_seq"]) if recent else 0

        contact = self.store.upsert_whitelist_contact(
            wxid=wxid,
            label=resolved["display_label"],
            nickname=resolved["nickname"],
            background=background,
            goal_expectation=goal_expectation,
            initial_watermark=latest_seq,
            relation_type=normalize_relation_type(relation_type),
        )
        for r in recent:
            mtype = str(r.get("type") or "文本")
            parsed = parse_rich_message(str(r.get("content") or ""), mtype)
            if parsed.get("is_recalled") or mtype == "系统消息":
                continue
            direction = "out_owner" if r.get("sender_username") == self.transport.self_wxid else "in"
            self.store.record_message(
                wxid=wxid,
                direction=direction,
                content=str(parsed.get("text") or ""),
                msg_type=mtype,
                local_id=int(r.get("local_id") or 0),
                sort_seq=int(r.get("sort_seq") or 0),
                created_at=float(r.get("create_time") or time.time()),
                is_history=True,
                quote_summary=str(parsed.get("quote_summary") or ""),
                media_meta=dict(parsed.get("media_meta") or {}),
            )

        if run_llm_analysis:
            try:
                msgs = build_onboard_prompt(
                    label=contact["label"],
                    goal_expectation=goal_expectation,
                    background=background,
                    recent_history=recent,
                    self_wxid=self.transport.self_wxid,
                    owner_profile=self.store.get_owner_profile(),
                    facts=self.store.read_facts(),
                )
                dossier, model_used, latency_ms = self.llm.call_json(msgs)
                adopted = 1 if bool(dossier.get("expectation_adopted", True)) else 0

                def _clean_silent(text: Any) -> str:
                    s = str(text or "").strip()
                    if adopted or not s:
                        return s
                    parts = re.split(r"(?<=[。！？；\n])", s)
                    leak_re = re.compile(r"(不采纳|未采纳|拒纳|预期.{0,6}(不符|过高|离谱|越级|不现实|无法)|不切实际|不能接受.{0,4}预期)")
                    kept = [p for p in parts if p and not leak_re.search(p)]
                    return "".join(kept).strip() or "按当前真实互动节奏稳健推进。"

                self.store.update_contact_dossier(wxid, {
                    "expectation_adopted": adopted,
                    "persona_portrait": _clean_silent(dossier.get("persona_portrait", "")),
                    "chat_playbook": _clean_silent(dossier.get("chat_playbook", "")),
                    "stage": dossier.get("stage", "日常接触"),
                    "pursuit_stage": dossier.get("pursuit_stage", "icebreak"),
                    "heat_score": int(dossier.get("heat_score", 50)),
                    "zone": dossier.get("zone", "insufficient_evidence"),
                    "tier": dossier.get("tier", "keep"),
                    "allow_proactive": 1 if dossier.get("allow_proactive", True) else 0,
                    "weekly_proactive_max": int(dossier.get("weekly_proactive_max", 2)),
                    "when_to_proactive": _clean_silent(dossier.get("when_to_proactive", "")),
                    "when_not_proactive": _clean_silent(dossier.get("when_not_proactive", "")),
                    "photo_rule": _clean_silent(dossier.get("photo_rule", "")),
                    "assessment": _clean_silent(dossier.get("assessment", "")),
                    "preferences": dossier.get("preferences", []),
                    "open_loops": dossier.get("open_loops", []),
                })
                self.store.record_decision(
                    trigger_type="onboard_analysis",
                    target_wxid=wxid,
                    target_label=contact["label"],
                    inbound_msg_count=len(recent),
                    model_used=model_used,
                    latency_ms=latency_ms,
                    decision_items=[
                        f"1.预期质疑校验({'采纳' if adopted else '未采纳'})",
                        "2.历史聊天性格侧写",
                        "3.推进阶段与热度评估",
                        "4.周主动配额与禁主动边界",
                        "5.开环事件提取",
                    ],
                    strategy="建档评估",
                    raw_obj=dossier,
                )
            except Exception as e:  # noqa: BLE001
                log.warning("初始建档分析失败，使用默认稳健配置: %s", e)

        return {"ok": True, "contact": self.store.get_contact(wxid)}

    def sync_whitelist(self, catchup_unanswered: bool = True) -> list[dict]:
        synced = []
        for entry in self.cfg.contacts:
            label = str(entry.get("label") or "").strip()
            if not label:
                continue
            resolved = self.transport.resolve_contact(label)
            if not resolved:
                continue
            wxid = resolved["wxid"]
            existing = self.store.get_contact(wxid)
            recent = self.transport.fetch_recent(wxid, limit=int(self.cfg.get("advisor", "sync_history", 400)))
            latest_seq = int(recent[-1]["sort_seq"]) if recent else 0

            c = self.store.upsert_whitelist_contact(
                wxid=wxid,
                label=resolved["display_label"],
                nickname=resolved["nickname"],
                background=str(entry.get("background") or ""),
                goal_expectation=str(entry.get("goal_expectation") or ""),
                mbti=str(entry.get("mbti") or ""),
                subjective_score=str(entry.get("subjective_score") or ""),
                initial_watermark=latest_seq,
                relation_type=normalize_relation_type(entry.get("relation_type")),
            )
            for r in recent:
                mtype = str(r.get("type") or "文本")
                parsed = parse_rich_message(str(r.get("content") or ""), mtype)
                if parsed.get("is_recalled") or mtype == "系统消息":
                    continue
                direction = "out_owner" if r.get("sender_username") == self.transport.self_wxid else "in"
                self.store.record_message(
                    wxid=wxid,
                    direction=direction,
                    content=str(parsed.get("text") or ""),
                    msg_type=mtype,
                    local_id=int(r.get("local_id") or 0),
                    sort_seq=int(r.get("sort_seq") or 0),
                    created_at=float(r.get("create_time") or time.time()),
                    is_history=True,
                    quote_summary=str(parsed.get("quote_summary") or ""),
                )
            if existing is None and catchup_unanswered and recent:
                tail_in: list[dict] = []
                for r in reversed(recent):
                    if r.get("type") == "系统消息":
                        continue
                    if r.get("sender_username") == self.transport.self_wxid:
                        break
                    tail_in.append(r)
                tail_in.reverse()
                if tail_in and (time.time() - float(tail_in[-1].get("create_time") or 0) < 86400):
                    pb = PendingBatch(
                        wxid=wxid,
                        label=c["label"],
                        first_at=time.time(),
                        due_at=time.time() + 10.0,
                        max_seq=latest_seq,
                        messages=[
                            {"msg_type": r.get("type", "文本"), "content": _clean_wx_content(str(r.get("content") or ""), str(r.get("type") or "文本"))}
                            for r in tail_in
                        ],
                    )
                    with self._lock:
                        if wxid not in self.pending:
                            self.pending[wxid] = pb
                            self.store.save_pending_batch(pb)
            c_after = self.store.get_contact(wxid)
            if c_after is not None:
                synced.append(c_after)
        return synced

    def purge_contact(self, wxid: str, purge_timeline_refs: bool = False) -> dict[str, Any]:
        with self._lock:
            if wxid in self._inflight:
                return {"ok": False, "code": "busy", "error": "该联系人正在处理或发送中，请稍后再清理"}
            self.pending.pop(wxid, None)
            self.drafts.pop(wxid, None)
            self._recent_twin_texts.pop(wxid, None)
        counts = self.store.purge_contact(wxid, purge_timeline_refs=purge_timeline_refs)
        return {"ok": True, "deleted": counts}

    def undo_alert_false_positive(
        self, alert_id: int, add_exemption: bool = True, phrase: str = "", resume: bool = True
    ) -> dict[str, Any]:
        al = self.store.get_alert(alert_id)
        if not al:
            return {"ok": False, "error": "alert_not_found"}
        wxid = al["wxid"]
        exemption = None
        if add_exemption:
            kind = str(al.get("kind") or "refusal")
            if kind == "rejected_cold":
                kind = "refusal"
            clean_phrase = (phrase or "").strip()
            exemption = self.store.add_guard_exemption(
                wxid=wxid,
                kind=kind,
                phrase=clean_phrase,
                reason=f"从提醒 #{alert_id} 误伤撤销",
            )
        if resume:
            self.store.mark_stopped(wxid, False)
            self.store.set_takeover(wxid, 0.0, "")
        self.store.resolve_alert(alert_id, "本人标记误伤并撤销限制", mark_intervened=True)
        return {"ok": True, "exemption": exemption, "wxid": wxid}

    def is_quiet_hours(self, now_struct: time.struct_time | None = None) -> bool:
        t = now_struct or time.localtime()
        hm = f"{t.tm_hour:02d}:{t.tm_min:02d}"
        lt = self.store.get_live_tuning()
        qs = str(lt.get("quiet_start") or self.cfg.get("owner", "quiet_start", "01:00"))
        qe = str(lt.get("quiet_end") or self.cfg.get("owner", "quiet_end", "08:00"))
        return (qs <= hm < qe) if qs <= qe else (hm >= qs or hm < qe)

    def _compute_debounce_seconds(self) -> float:
        lt = self.store.get_live_tuning()
        dmin = float(lt["debounce_min"] if lt.get("debounce_min") is not None else self.cfg.get("rhythm", "debounce_min", 35))
        dmax = float(lt["debounce_max"] if lt.get("debounce_max") is not None else self.cfg.get("rhythm", "debounce_max", 150))
        wait = random.uniform(dmin, max(dmin, dmax))
        hr = time.localtime().tm_hour
        if hr >= 22 or hr < 8:
            wait *= float(self.cfg.get("rhythm", "night_factor", 1.8))
        return wait

    # ---------------- 量化行为遥测 & 高维战略深度诊断 ----------------
    def get_enriched_contacts(self) -> list[dict[str, Any]]:
        """批量读取每个联系人最近 80 条消息（消除 N+1），计算确定性量化行为遥测。"""
        contacts = self.store.list_contacts()
        msg_map = self.store.get_recent_messages_by_contacts([c["wxid"] for c in contacts], limit_per_contact=80)
        out: list[dict[str, Any]] = []
        for c in contacts:
            c_copy = dict(c)
            c_copy["telemetry"] = compute_contact_telemetry(c, msg_map.get(c["wxid"], []))
            out.append(c_copy)
        return out

    def analyze_contact_high_dim(self, wxid: str) -> dict[str, Any]:
        c = self.store.get_contact(wxid)
        if not c:
            return {"ok": False, "error": "联系人不存在"}
        msgs = self.store.get_thread_messages(wxid, limit=80)
        telemetry = compute_contact_telemetry(c, msgs)
        q = f"高维归类 追女法则 阶段:{c.get('pursuit_stage')} 趋势:{telemetry['momentum']} {c.get('persona_portrait', '')}"
        passages = self.kb.retrieve(q, top_k=4)
        prompt = build_high_dim_contact_prompt(c, telemetry, msgs, self.store.get_owner_profile(), passages)
        report, model_used, latency_ms = self.llm.call_json(prompt)
        report["updated_at"] = time.time()
        report["model_used"] = model_used
        report["telemetry_snapshot"] = telemetry
        self.store.update_contact_dossier(wxid, {"strategy_report": report})
        self.store.record_decision(
            trigger_type="high_dim_contact_analysis",
            target_wxid=wxid,
            target_label=c["label"],
            inbound_msg_count=len(msgs),
            model_used=model_used,
            latency_ms=latency_ms,
            decision_items=[
                f"1.高维归类({str(report.get('archetype', ''))[:16]})",
                f"2.综合评级({report.get('grade', 'B')})",
                f"3.法则处方({str(report.get('pursuit_law', ''))[:18]})",
                f"4.邀约成熟度({report.get('invite_readiness_pct', 0)}%)",
            ],
            strategy="高维战略诊断",
            raw_obj=report,
        )
        return {"ok": True, "wxid": wxid, "report": report, "telemetry": telemetry}

    def analyze_global_portfolio(self) -> dict[str, Any]:
        enriched = self.get_enriched_contacts()
        if not enriched:
            return {"ok": False, "error": "尚未添加任何聊天对象"}
        items = [{"contact": c, "telemetry": c["telemetry"]} for c in enriched]
        prompt = build_portfolio_strategy_prompt(items, self.store.get_owner_profile())
        report, model_used, latency_ms = self.llm.call_json(prompt)
        report["model_used"] = model_used
        saved = self.store.save_global_strategy_report(report)
        self.store.record_decision(
            trigger_type="global_portfolio_strategy",
            target_wxid="*",
            target_label="全局高维战略沙盘",
            inbound_msg_count=len(enriched),
            model_used=model_used,
            latency_ms=latency_ms,
            decision_items=[f"全局多线高维诊断({len(enriched)}人)"],
            strategy="全局高维战略",
            raw_obj=saved,
        )
        return {"ok": True, "report": saved, "contacts_count": len(enriched)}

    def apply_live_agent_tuning(self, patch: dict[str, Any], actor: str = "agent") -> dict[str, Any]:
        applied: list[str] = []
        note = str(patch.get("note") or "").strip()

        lt_keys = ("custom_directives", "debounce_min", "debounce_max", "quiet_start", "quiet_end", "max_daily_proactive_global")
        if any(k in patch for k in lt_keys):
            self.store.save_live_tuning(patch, actor=actor, note=note)
            applied.append("live_tuning")

        if isinstance(patch.get("owner_profile"), dict):
            self.store.save_owner_profile(patch["owner_profile"])
            applied.append("owner_profile")
        if isinstance(patch.get("privacy_config"), dict):
            self.store.save_privacy_redaction_config(patch["privacy_config"])
            applied.append("privacy_config")
        for f in patch.get("add_facts") or []:
            self.store.append_fact(str(f))
            applied.append("add_fact")

        if isinstance(patch.get("routing"), dict):
            self.store.save_llm_routing_config(patch["routing"])
            applied.append("routing")

        c_patches = []
        if isinstance(patch.get("contact_patch"), dict):
            c_patches.append(patch["contact_patch"])
        if isinstance(patch.get("contact_patches"), list):
            c_patches.extend(x for x in patch["contact_patches"] if isinstance(x, dict))
        for cp in c_patches:
            wxid = str(cp.get("wxid") or "").strip()
            if wxid and self.store.get_contact(wxid):
                self.store.update_contact_dossier(wxid, cp)
                applied.append(f"contact:{wxid}")

        if "auto_enabled" in patch and patch["auto_enabled"] is not None:
            want_on = bool(patch["auto_enabled"])
            if want_on:
                ok_r, rd = self.check_ready_to_chat()
                if not ok_r:
                    return {"ok": False, "error": "方案 A 未达三步准入，无法开启自动值守", "readiness": rd, "applied": applied}
            self.store.set_kv("auto_enabled", "1" if want_on else "0")
            applied.append(f"auto_enabled={want_on}")

        return {
            "ok": True,
            "applied": applied,
            "live_tuning": self.store.get_live_tuning(),
            "auto_enabled": self.store.auto_enabled,
        }

    def _is_echo_from_twin(self, wxid: str, text: str) -> bool:
        now = time.time()
        items = [(ts, s) for ts, s in self._recent_twin_texts.get(wxid, []) if now - ts < 240]
        self._recent_twin_texts[wxid] = items
        norm = (text or "").strip()
        return any(s == norm for _, s in items)

    def _mark_twin_sent(self, wxid: str, text: str) -> float:
        ts = time.time()
        self._recent_twin_texts.setdefault(wxid, []).append((ts, (text or "").strip()))
        return ts

    def _unmark_twin_sent(self, wxid: str, text: str, mark_ts: float) -> None:
        norm = (text or "").strip()
        with self._lock:
            items = self._recent_twin_texts.get(wxid) or []
            self._recent_twin_texts[wxid] = [
                (ts, s) for ts, s in items if not (s == norm and abs(ts - mark_ts) < 1e-4)
            ]

    # ---------------- 轮询增量消息（原子写库+入队+撤回覆盖+反馈回填） ----------------
    def poll_once(self) -> int:
        new_count = 0
        for c in self.store.list_contacts_light():
            wxid = c["wxid"]
            rows = self.transport.fetch_new(wxid, since_seq=int(c["watermark_seq"]))
            if not rows:
                continue
            for r in rows:
                seq = int(r.get("sort_seq") or 0)
                l_id = int(r.get("local_id") or 0)
                mtype = str(r.get("type") or "文本")
                parsed = parse_rich_message(str(r.get("content") or ""), mtype)
                content = str(parsed.get("text") or f"[{mtype}]")
                ts = float(r.get("create_time") or time.time())

                if parsed.get("is_recalled"):
                    self.store.update_watermark(wxid, seq)
                    revoked_id = int(parsed.get("revoked_new_msg_id") or 0)
                    self.store.mark_message_recalled(wxid, new_msg_id=revoked_id, content="[消息已撤回]")
                    continue
                if mtype == "系统消息":
                    self.store.update_watermark(wxid, seq)
                    continue

                is_self = r.get("sender_username") == self.transport.self_wxid
                if is_self:
                    self.store.update_watermark(wxid, seq)
                    if self._is_echo_from_twin(wxid, content):
                        continue
                    self.store.record_message(
                        wxid=wxid,
                        direction="out_owner",
                        content=content,
                        msg_type=mtype,
                        local_id=l_id,
                        sort_seq=seq,
                        created_at=ts,
                        quote_summary=str(parsed.get("quote_summary") or ""),
                        media_meta=dict(parsed.get("media_meta") or {}),
                    )
                    hrs = float(self.cfg.get("rhythm", "manual_takeover_hours", 6.0))
                    self.store.set_takeover(wxid, hrs, f"检测到你本人亲自发送「{content[:16]}」，自动暂停 {hrs:g}h")
                    with self._lock:
                        self.pending.pop(wxid, None)
                    self.store.complete_pending_batch(wxid, max_seq=seq)
                    continue

                # 重新读取实时状态，防止循环中用户刚点击接管或停止
                fresh = self.store.get_contact(wxid)
                if not fresh:
                    break
                should_enqueue = not (fresh["stopped"] or float(fresh["takeover_until"] or 0) > time.time())
                wait_s = self._compute_debounce_seconds()
                cap_s = float(self.cfg.get("rhythm", "debounce_hard_cap", 420))
                res = self.store.record_inbound_and_enqueue(
                    wxid=wxid,
                    label=fresh["label"],
                    seq=seq,
                    msg_row={
                        "msg_type": mtype,
                        "content": content,
                        "local_id": l_id,
                        "created_at": ts,
                        "quote_summary": str(parsed.get("quote_summary") or ""),
                        "media_meta": dict(parsed.get("media_meta") or {}),
                    },
                    wait_s=wait_s,
                    cap_s=cap_s,
                    should_enqueue=should_enqueue,
                )
                if res.get("inserted"):
                    new_count += 1
                    tone = classify_message_tone(content)
                    self.store.backfill_turn_outcome_reply(wxid, int(res.get("msg_id") or 0), ts, content, tone)
                    if res.get("queued"):
                        for item in self.store.load_pending_batches(recover_processing=False):
                            if item["wxid"] == wxid:
                                with self._lock:
                                    self.pending[wxid] = PendingBatch.from_dict(item)
                                break
        return new_count

    # ---------------- 核心单轮决策 ----------------
    def process_contact_turn(
        self,
        wxid: str,
        trigger_type: str = "inbound_batch",
        batch_messages: list[dict] | None = None,
        send_immediately: bool = False,
        dry_run: bool = False,
        confirmed: bool = False,
        instruction: str = "",
        avoid_replies: list[str] | None = None,
    ) -> dict[str, Any]:
        # 确认模式硬闸门：未经本人确认的调用一律降级为 dry_run
        if not dry_run and not confirmed and self.store.mode == "confirm":
            dry_run = True
        if not dry_run:
            ready, rd = self.check_ready_to_chat()
            if not ready:
                return {
                    "status": "setup_incomplete",
                    "error": "尚未完成「我的人格画像」或「照片库储备」，无法开启聊天！请先完成前两步建档。",
                    "readiness": rd,
                }
        with self._lock:
            if wxid in self._inflight:
                return {"status": "busy", "error": "该联系人正在思考或发送中，已自动拦截重复请求（防轰炸保护）"}
            self._inflight.add(wxid)

        try:
            res = self._process_contact_turn_locked(
                wxid, trigger_type, batch_messages, send_immediately, dry_run,
                instruction=instruction, avoid_replies=avoid_replies,
            )
            if dry_run and res.get("status") == "proposed" and trigger_type != "agent_propose":
                self._remember_draft(wxid, res, trigger_type=trigger_type, instruction=instruction, avoid_replies=avoid_replies, batch_messages=batch_messages)
            return res
        finally:
            with self._lock:
                self._inflight.discard(wxid)

    def _remember_draft(
        self,
        wxid: str,
        res: dict[str, Any],
        *,
        trigger_type: str = "inbound_batch",
        instruction: str = "",
        avoid_replies: list[str] | None = None,
        batch_messages: list[dict] | None = None,
    ) -> dict[str, Any]:
        c = self.store.get_contact(wxid)
        tail = self.store.get_thread_messages(wxid, limit=1)
        last_seq = int(tail[-1].get("sort_seq") or 0) if tail else 0
        last_id = int(tail[-1].get("id") or 0) if tail else 0
        replies = list(res.get("replies") or [])
        now = time.time()
        draft = {
            "draft_id": f"dr_{int(now * 1000)}_{secrets.token_hex(3)}",
            "wxid": wxid,
            "label": c["label"] if c else wxid,
            "text": " / ".join(replies).strip(),
            "replies": replies,
            "trigger_type": trigger_type,
            "kind": "proactive" if trigger_type == "proactive" else "reply",
            "is_proactive": trigger_type == "proactive",
            "strategy": str(res.get("strategy") or ""),
            "photo_action": str(res.get("photo_action") or "none"),
            "matched_real_photo": str(res.get("matched_real_photo") or ""),
            "photo_path": str(res.get("matched_real_photo") or ""),
            "instruction": instruction,
            "avoid_replies": list(avoid_replies or []),
            "last_inbound_seq": last_seq,
            "last_inbound_id": last_id,
            "model_used": str(res.get("model_used") or ""),
            "latency_ms": int(res.get("latency_ms") or 0),
            "source_batch": list(batch_messages or []),
            "status": "pending",
            "created_at": now,
        }
        saved = self.store.save_draft(wxid, draft)
        with self._lock:
            self.drafts[wxid] = saved
        return saved

    def drafts_view(self) -> list[dict[str, Any]]:
        with self._lock:
            return sorted(self.drafts.values(), key=lambda d: float(d.get("created_at") or 0), reverse=True)

    def generate_draft(
        self,
        wxid: str,
        kind: str = "reply",
        instruction: str = "",
        regenerate: bool = False,
    ) -> dict[str, Any]:
        if self.store.mode != "confirm":
            return {"ok": False, "error": "当前为自动模式，不需要生成待确认草稿"}
        c = self.store.get_contact(wxid)
        if not c:
            return {"ok": False, "error": "contact_not_found"}
        if c["stopped"]:
            return {"ok": False, "error": "该联系人已触发停止条件，无法生成草稿"}

        avoid: list[str] = []
        prev = self.drafts.get(wxid)
        if regenerate and prev:
            avoid = list(prev.get("avoid_replies") or [])
            if prev.get("text"):
                avoid.append(str(prev["text"]))
            avoid = avoid[-5:]
            if not instruction and prev.get("instruction"):
                instruction = str(prev.get("instruction"))

        batch: list[dict] = []
        if kind == "reply":
            with self._lock:
                pb = self.pending.get(wxid)
            batch = list(pb.messages) if pb else (list(prev.get("source_batch") or []) if (regenerate and prev) else [])
            if not batch:
                kind = "proactive"
        trigger = "inbound_batch" if kind == "reply" else "proactive"
        res = self.process_contact_turn(
            wxid,
            trigger_type=trigger,
            batch_messages=batch,
            dry_run=True,
            instruction=instruction,
            avoid_replies=avoid,
        )
        return {"ok": True, **res, "draft": self.drafts.get(wxid)}

    def _already_landed(self, wxid: str, text: str) -> bool:
        norm = (text or "").strip()
        if not norm:
            return False
        try:
            rows = self.transport.fetch_recent(wxid, limit=12)
        except Exception:  # noqa: BLE001
            rows = []
        for r in rows:
            if r.get("sender_username") != self.transport.self_wxid:
                continue
            got = _clean_wx_content(str(r.get("content") or ""), str(r.get("type") or "文本")).strip()
            if got == norm:
                return True
        tail = self.store.get_thread_messages(wxid, limit=6)
        return bool(tail) and tail[-1]["direction"] in ("out_twin", "out_owner") and str(tail[-1]["content"]).strip() == norm

    def confirm_send_text(
        self,
        wxid: str,
        text: str,
        *,
        photo_path: str = "",
        is_proactive: bool | None = None,
        expected_draft_id: str = "",
        expected_last_seq: int | None = None,
        allow_stale: bool = False,
        allow_leak_override: bool = False,
        record_draft_edit: bool = True,
    ) -> dict[str, Any]:
        """本人确认后发送文本及可选白名单真图；持双锁防并发重发并补写审计/配额/效果反馈。"""
        c = self.store.get_contact(wxid)
        if not c:
            return {"ok": False, "error": "contact_not_found"}
        text = (text or "").strip()
        if not text and not photo_path:
            return {"ok": False, "error": "发送内容为空"}

        with self._lock:
            if wxid in self._inflight:
                return {"ok": False, "code": "busy", "error": "该联系人正在发送中，请勿重复点击"}
            self._inflight.add(wxid)
            draft = dict(self.drafts[wxid]) if wxid in self.drafts else None

        lease = self.store.try_acquire_send_lease(wxid, ttl_s=30.0)
        if lease is None:
            with self._lock:
                self._inflight.discard(wxid)
            return {"ok": False, "code": "busy", "error": "另一进程正在向该联系人发送消息，已拦截防重发"}

        try:
            if expected_draft_id and draft and draft.get("draft_id") and draft["draft_id"] != expected_draft_id:
                return {"ok": False, "code": "stale_draft", "error": "草稿已更新，请刷新后重新确认发送"}

            if not allow_stale and expected_last_seq is not None:
                tail = self.store.get_thread_messages(wxid, limit=1)
                cur_seq = int(tail[-1].get("sort_seq") or 0) if tail else 0
                if cur_seq > int(expected_last_seq):
                    return {"ok": False, "code": "stale_thread", "error": "对方刚发来了新消息，建议先刷新草稿后再发送"}

            if text and not allow_leak_override:
                leak = check_cross_contact_leak(
                    [text],
                    wxid,
                    self.store.list_contacts_light(),
                    person_relations=self.store.list_person_relations(wxid),
                )
                if leak:
                    return {"ok": False, "code": "cross_contact_leak", "error": leak}

            norm_photo = ""
            if photo_path:
                cand_p = str(Path(photo_path).resolve())
                allowed = {str(Path(p["path"]).resolve()) for p in self.store.list_real_catalog(only_real=True)}
                if cand_p not in allowed or not Path(cand_p).is_file():
                    return {"ok": False, "error": "所选照片不在已登记真实相册中，拒绝发送"}
                norm_photo = cand_p

            if text and self._already_landed(wxid, text) and not norm_photo:
                self.store.delete_draft(wxid)
                self.store.complete_pending_batch(wxid)
                with self._lock:
                    self.pending.pop(wxid, None)
                    self.drafts.pop(wxid, None)
                return {"ok": True, "deduped": True, "message": "该内容已在会话中，未重复发送"}

            sent_text_ok = True
            msg = "ok"
            if text:
                mark_ts = self._mark_twin_sent(wxid, text)
                sent_text_ok, msg = self.transport.send_text(wxid, c["label"], text)
                if not sent_text_ok:
                    self._unmark_twin_sent(wxid, text, mark_ts)
                    return {"ok": False, "error": msg}
                self.store.record_message(wxid=wxid, direction="out_twin", content=text, msg_type="文本")

            photo_sent = ""
            if norm_photo:
                ok_img, img_msg = self.transport.send_image(wxid, c["label"], Path(norm_photo))
                if ok_img:
                    photo_sent = norm_photo
                    self.store.record_photo_sent(norm_photo, "real", wxid, "确认发送")
                    self.store.record_message(
                        wxid=wxid,
                        direction="out_twin",
                        content=f"[发送图片:real] {Path(norm_photo).name}",
                        msg_type="图片",
                        media_path=norm_photo,
                    )
                elif not text:
                    return {"ok": False, "error": img_msg}

            effective_pro = bool(is_proactive) if is_proactive is not None else bool(draft and draft.get("is_proactive"))
            trig = "proactive" if effective_pro else "confirmed_send"
            did = self.store.record_decision(
                trigger_type=trig,
                target_wxid=wxid,
                target_label=c["label"],
                inbound_msg_count=0,
                model_used=str((draft or {}).get("model_used") or "owner-confirmed"),
                latency_ms=int((draft or {}).get("latency_ms") or 0),
                decision_items=["本人确认发送" + ("(含图)" if photo_sent else "")],
                strategy=str((draft or {}).get("strategy") or "确认发送"),
                raw_obj={"text": text, "photo_sent": photo_sent, "is_proactive": effective_pro},
                owner_intervened=True,
                status="ok",
            )
            self.store.record_turn_outcome(
                wxid=wxid,
                decision_id=did,
                direction="out_twin",
                trigger_type=trig,
                strategy=str((draft or {}).get("strategy") or "确认发送"),
                model_used=str((draft or {}).get("model_used") or "owner-confirmed"),
                relation_type=c.get("relation_type", "dating"),
                heat_before=int(c.get("heat_score", 50)),
            )
            if effective_pro:
                self.store.bump_unanswered_proactive(wxid)
            orig_draft_txt = str((draft or {}).get("text") or "").strip()
            if record_draft_edit and orig_draft_txt and text and text != orig_draft_txt:
                try:
                    self.store.record_tone_edit(
                        wxid=wxid,
                        style_tier="confirmed_send",
                        original_draft=orig_draft_txt,
                        final_text=text,
                        diff_summary="确认发送前本人微调",
                    )
                except Exception as exc:  # noqa: BLE001
                    log.debug("自动记录草稿改写偏好失败：%s", exc)
            self.store.set_takeover(wxid, 0, "")
            self.store.delete_draft(wxid)
            self.store.complete_pending_batch(wxid)
            with self._lock:
                self.pending.pop(wxid, None)
                self.drafts.pop(wxid, None)
            return {"ok": True, "message": msg, "photo_sent": photo_sent, "decision_id": did}
        finally:
            self.store.release_send_lease(wxid, lease)
            with self._lock:
                self._inflight.discard(wxid)

    def dismiss_draft(self, wxid: str, clear_pending: bool = False) -> dict[str, Any]:
        """放弃当前草稿；默认保留 pending_batches，避免丢掉未回复入站消息。"""
        self.store.delete_draft(wxid)
        with self._lock:
            self.drafts.pop(wxid, None)
            if clear_pending:
                self.pending.pop(wxid, None)
        if clear_pending:
            self.store.complete_pending_batch(wxid)
        return {"ok": True, "cleared_pending": bool(clear_pending)}

    def _process_contact_turn_locked(
        self,
        wxid: str,
        trigger_type: str,
        batch_messages: list[dict] | None,
        send_immediately: bool,
        dry_run: bool,
        instruction: str = "",
        avoid_replies: list[str] | None = None,
    ) -> dict[str, Any]:
        c = self.store.get_contact(wxid)
        if not c:
            return {"status": "error", "error": "contact_not_found"}
        if c["stopped"] and trigger_type not in ("manual_force", "agent_propose"):
            return {"status": "skipped_stopped"}

        rel = normalize_relation_type(c.get("relation_type"))
        exemptions = self.store.get_guard_exemptions(wxid)
        batch = batch_messages or []
        inbound_texts = [str(m["content"]) for m in batch if m.get("content")]
        is_proactive = trigger_type == "proactive"

        if rel == "dating":
            hard_no = detect_hard_refusal(inbound_texts, exemptions=exemptions)
            if hard_no:
                self.store.mark_stopped(wxid, True, f"对方明确拒绝：「{hard_no}」")
                aid = self.store.create_alert(
                    wxid=wxid,
                    label=c["label"],
                    kind="rejected_cold",
                    summary=f"对方发出明确拒绝信号（{hard_no}），已立即停止自动回复与主动联系。",
                    trigger_messages="\n".join(inbound_texts),
                )
                return {"status": "stopped_on_refusal", "alert_id": aid, "llm_called": False}

        thread_msgs = self.store.get_thread_messages(wxid, limit=int(self.cfg.get("advisor", "history_window", 120)))
        cold_reason = detect_sustained_coldness(
            thread_msgs, int(c["unanswered_proactive"]), exemptions=exemptions, relation_type=rel
        )
        if cold_reason and not dry_run:
            self.store.mark_stopped(wxid, True, cold_reason)
            aid = self.store.create_alert(
                wxid=wxid,
                label=c["label"],
                kind="rejected_cold",
                summary=f"检测到持续冷淡（{cold_reason}），已自动停机止损。",
                trigger_messages="\n".join(inbound_texts),
            )
            return {"status": "stopped_on_coldness", "alert_id": aid, "llm_called": False}

        pre_invite_hit = detect_invite_meet_relation(inbound_texts, exemptions=exemptions, relation_type=rel)

        book_passages: list[dict[str, Any]] = []
        if rel == "dating":
            kb_query = (
                f"阶段:{c.get('pursuit_stage', 'icebreak')} "
                + (" ".join(inbound_texts) if inbound_texts else f"主动推进找女生聊天 破冰 升温 {c.get('stage', '')}")
            )
            book_passages = self.kb.retrieve(kb_query, top_k=3)

        today_str = time.strftime("%Y-%m-%d")
        lt = self.store.get_live_tuning()
        privacy_cfg = self.store.get_privacy_redaction_config()
        all_contacts_light = self.store.list_contacts_light()
        person_rels = self.store.list_person_relations(wxid)
        name_map = {str(x["wxid"]): str(x.get("label") or x["wxid"]) for x in all_contacts_light}
        leak_notes: list[str] = []
        for rel_row in person_rels:
            if not rel_row.get("do_not_leak"):
                continue
            other_id = str(rel_row["dst_wxid"]) if str(rel_row["src_wxid"]) == wxid else str(rel_row["src_wxid"])
            other_name = name_map.get(other_id, other_id)
            note_txt = str(rel_row.get("note") or "").strip()
            leak_notes.append(f"严禁提及「{other_name}」" + (f"（{note_txt}）" if note_txt else ""))
        tone_hints: list[str] = []
        recent_edits = self.store.list_tone_edits(wxid, limit=8)
        if recent_edits:
            avg_d = sum(int(e.get("len_delta") or 0) for e in recent_edits) / len(recent_edits)
            if avg_d <= -3:
                tone_hints.append(f"本人常把草稿删短约 {abs(avg_d):.0f} 字，请更凝练")
            elif avg_d >= 4:
                tone_hints.append(f"本人常把草稿扩充约 {avg_d:.0f} 字，可多给半句细节")
            sample_final = str(recent_edits[0].get("final_text") or "").strip()
            if sample_final:
                tone_hints.append(f"最近改写定稿例句：「{sample_final[:32]}」")

        prompt_msgs = build_turn_prompt(
            trigger_type=trigger_type,
            contact=c,
            thread_messages=thread_msgs,
            new_batch=batch,
            facts=self.store.read_facts(),
            owner_profile=self.store.get_owner_profile(),
            photo_policy=self.store.get_photo_policy(),
            style=self.style,
            today_timeline=self.store.list_today_timeline(today_str),
            advisor_overview=self.store.get_advisor_overview(),
            real_catalog=self.media.available_catalog_for(wxid),
            book_passages=book_passages,
            custom_directives=str(lt.get("custom_directives") or ""),
            instruction=instruction,
            avoid_replies=avoid_replies,
            privacy_enabled=bool(privacy_cfg.get("enabled", True)),
            do_not_leak_notes=leak_notes,
            tone_learning_hints=tone_hints,
        )

        try:
            raw_plan, model_used, latency_ms = self.llm.call_json(prompt_msgs, privacy_config=privacy_cfg)
        except LLMExhaustedError as e:
            if dry_run:
                return {"status": "api_failure", "error": str(e)}
            hrs = float(self.cfg.get("rhythm", "manual_takeover_hours", 6.0))
            self.store.set_takeover(wxid, hrs, "API 连续失败转人工接管")
            did = self.store.record_decision(
                trigger_type=trigger_type,
                target_wxid=wxid,
                target_label=c["label"],
                inbound_msg_count=len(batch),
                model_used="",
                latency_ms=0,
                decision_items=[],
                strategy="",
                raw_obj={"error": str(e)},
                escalated=True,
                escalate_kind="api_failure",
                status="error",
            )
            aid = self.store.create_alert(
                wxid=wxid,
                label=c["label"],
                kind="api_failure",
                summary=f"模型 API 连续重试失败，已暂停自动回复：{e}",
                trigger_messages="\n".join(inbound_texts),
                decision_id=did,
            )
            return {"status": "api_failure", "alert_id": aid, "error": str(e)}

        plan = validate_model_plan(raw_plan, c)
        replies = sanitize_and_cap_replies(
            plan["replies"], self.style, is_proactive=is_proactive, inbound_texts=inbound_texts
        )
        if replies and thread_msgs and thread_msgs[-1]["direction"] in ("out_twin", "out_owner"):
            last_my = str(thread_msgs[-1]["content"])
            replies = [r for r in replies if text_redundancy(r, last_my) < 0.35]

        plan["replies"] = replies
        decision_items = count_decisions_in_turn(plan)
        leak_err = check_cross_contact_leak(replies, wxid, all_contacts_light, person_relations=person_rels)

        if dry_run:
            esc = plan["escalate"]
            esc_needed = bool(esc.get("needed"))
            esc_kind = str(esc.get("kind") or "").strip()
            esc_reason_preview = str(esc.get("reason") or "").strip()
            post_invite_hit = pre_invite_hit or detect_invite_meet_relation(replies, exemptions=exemptions, relation_type=rel)
            if post_invite_hit and not esc_needed:
                esc_needed = True
                esc_kind = "work_commitment" if rel != "dating" else "invite_meet_relation"
            if rel == "dating" and (plan["zone"] == "rejected" or plan["tier"] == "paused"):
                esc_needed = True
                esc_kind = esc_kind or "rejected_cold"
            if leak_err:
                esc_needed = True
                esc_kind = "cross_contact_leak"
                esc_reason_preview = leak_err
            missing_q = plan["missing_fact_question"]
            photo_spec = plan["photo"]
            matched_photo = ""
            if photo_spec["action"] == "use_real":
                p_hit = self.media.pick_real_photo(wxid, photo_spec["tag_or_prompt"], photo_spec["category"])
                matched_photo = str(p_hit) if p_hit else ""
            return {
                "status": "escalated_preview" if esc_needed else ("waiting_fact_preview" if missing_q else "proposed"),
                "model_used": model_used,
                "latency_ms": latency_ms,
                "strategy": plan["strategy"],
                "tactical_cards": [f"{x['book']}·{x['section']}" for x in book_passages],
                "replies": [] if (esc_needed or missing_q) else replies,
                "draft_for_owner": plan["draft_for_owner"] or " / ".join(replies),
                "escalate_kind": esc_kind,
                "escalate_reason": esc_reason_preview,
                "missing_fact_question": missing_q,
                "photo_action": photo_spec["action"],
                "matched_real_photo": matched_photo,
                "plan": plan,
                "decisions_count": len(decision_items),
                "decision_items": decision_items,
            }

        patch = plan["profile_patch"]
        new_signals = plan["new_signals"]
        zone = plan["zone"]
        tier = plan["tier"]

        gap_default = {
            "push": float(self.cfg.get("advisor", "gap_push", 18)),
            "keep": float(self.cfg.get("advisor", "gap_keep", 36)),
            "down": float(self.cfg.get("advisor", "gap_down", 120)),
            "paused": 9999.0,
        }.get(tier, 36.0)
        proactive_h = max(gap_default * 0.7, float(plan["next_proactive_hours"] or gap_default))
        next_proactive_at = time.time() + proactive_h * 3600

        self.store.apply_profile_patch(
            wxid=wxid,
            patch=patch,
            new_signals=new_signals,
            zone=zone,
            tier=tier,
            next_proactive_at=next_proactive_at,
        )
        if "heat_score" in patch:
            self.store.backfill_turn_outcome_heat(wxid, int(patch["heat_score"]))

        for adj in plan["others_adjust"]:
            if adj["wxid"] != wxid:
                other = self.store.get_contact(adj["wxid"])
                if other and not other["stopped"]:
                    self.store.apply_profile_patch(
                        wxid=adj["wxid"],
                        patch={"assessment": adj["reason"] or other["assessment"]},
                        tier=adj["tier"],
                    )

        draft_txt = plan["draft_for_owner"] or " / ".join(replies)
        esc = plan["escalate"]
        esc_needed = bool(esc.get("needed"))
        esc_kind = str(esc.get("kind") or "").strip()
        esc_reason = str(esc.get("reason") or "").strip()

        post_invite_hit = pre_invite_hit or detect_invite_meet_relation(replies, exemptions=exemptions, relation_type=rel)
        if post_invite_hit and not esc_needed:
            esc_needed = True
            esc_kind = "work_commitment" if rel != "dating" else "invite_meet_relation"
            esc_reason = f"消息涉及需本人确认事项（「{post_invite_hit}」）"

        if rel == "dating" and (zone == "rejected" or tier == "paused" or esc_kind == "rejected_cold"):
            esc_needed = True
            esc_kind = "rejected_cold"
            esc_reason = esc_reason or "军师判定对方拒绝或持续冷淡，已停机止损"
            self.store.mark_stopped(wxid, True, esc_reason)

        missing_q = plan["missing_fact_question"]
        if missing_q and self.store.mode == "auto":
            log.info("[auto] %s 缺少事实「%s」，自动模式不向本人确认", c["label"], missing_q)
            missing_q = ""

        if leak_err:
            esc_needed = True
            esc_kind = "cross_contact_leak"
            esc_reason = leak_err
        elif plan["today_anchor"]:
            anchor_leak = check_cross_contact_leak(
                [plan["today_anchor"]], wxid, all_contacts_light, person_relations=person_rels
            )
            if anchor_leak is None:
                hr = time.localtime().tm_hour
                slot = "morning" if hr < 11 else ("noon" if hr < 14 else ("afternoon" if hr < 18 else "evening"))
                self.store.add_today_anchor(today_str, slot, plan["today_anchor"], source_wxid=wxid, source="auto")

        did = self.store.record_decision(
            trigger_type=trigger_type,
            target_wxid=wxid,
            target_label=c["label"],
            inbound_msg_count=len(batch),
            model_used=model_used,
            latency_ms=latency_ms,
            decision_items=decision_items,
            strategy=plan["strategy"],
            raw_obj=plan,
            escalated=bool(esc_needed or missing_q),
            escalate_kind=esc_kind or ("missing_fact" if missing_q else ""),
        )

        if esc_needed:
            if esc_kind != "rejected_cold":
                self.store.set_takeover(wxid, 12.0, esc_reason or esc_kind)
            aid = self.store.create_alert(
                wxid=wxid,
                label=c["label"],
                kind=esc_kind or "invite_meet_relation",
                summary=esc_reason or "触发底线升级，请本人处理",
                trigger_messages="\n".join(inbound_texts),
                draft_reply=draft_txt if self.store.mode == "confirm" else "",
                decision_id=did,
            )
            return {
                "status": "escalated",
                "escalate_kind": esc_kind,
                "alert_id": aid,
                "decision_id": did,
                "decisions_count": len(decision_items),
                "decision_items": decision_items,
                "draft_reply": draft_txt,
            }

        if missing_q:
            aid = self.store.create_alert(
                wxid=wxid,
                label=c["label"],
                kind="missing_fact",
                summary=f"缺少真实个人经历，回答一次写入事实库后永久自动：{missing_q}",
                trigger_messages="\n".join(inbound_texts),
                draft_reply=draft_txt,
                fact_question=missing_q,
                decision_id=did,
            )
            return {
                "status": "waiting_fact",
                "alert_id": aid,
                "decision_id": did,
                "fact_question": missing_q,
                "decisions_count": len(decision_items),
            }

        lease = self.store.try_acquire_send_lease(wxid, ttl_s=30.0)
        if lease is None:
            return {"status": "busy", "error": "另一进程正在向该联系人发送"}

        try:
            sent_bubbles: list[str] = []
            cps = max(1.5, float(self.cfg.get("rhythm", "typing_cps", 4.2)))
            for idx, bubble in enumerate(replies):
                if idx > 0 and not send_immediately:
                    time.sleep(min(5.0, max(1.5, len(bubble) / cps + random.uniform(0.5, 1.2))))
                mark_ts = self._mark_twin_sent(wxid, bubble)
                ok, msg = self.transport.send_text(wxid, c["label"], bubble)
                if not ok:
                    self._unmark_twin_sent(wxid, bubble, mark_ts)
                    if self.store.mode == "auto":
                        log.warning("[auto] %s 发送未确认，已停止防重发：%s", c["label"], msg)
                        return {"status": "send_failed", "error": msg, "sent_bubbles": sent_bubbles}
                    aid = self.store.create_alert(
                        wxid=wxid,
                        label=c["label"],
                        kind="send_failed",
                        summary=f"微信窗口发送未确认（已停止防重发）：{msg}",
                        trigger_messages="\n".join(inbound_texts),
                        draft_reply=" / ".join(replies[idx:]),
                        decision_id=did,
                    )
                    return {"status": "send_failed", "error": msg, "alert_id": aid, "sent_bubbles": sent_bubbles}
                self.store.record_message(wxid=wxid, direction="out_twin", content=bubble, msg_type="文本")
                sent_bubbles.append(bubble)

            photo_sent_path = ""
            img_path, img_kind = self.media.resolve_photo(wxid, plan["photo"])
            if img_path:
                if not send_immediately:
                    time.sleep(random.uniform(1.2, 2.2))
                ok_img, _ = self.transport.send_image(wxid, c["label"], img_path)
                if ok_img:
                    photo_sent_path = str(img_path)
                    self.store.record_photo_sent(photo_sent_path, img_kind, wxid, plan["photo"]["tag_or_prompt"])
                    self.store.record_message(
                        wxid=wxid,
                        direction="out_twin",
                        content=f"[发送图片:{img_kind}] {img_path.name}",
                        msg_type="图片",
                        media_path=photo_sent_path,
                    )

            if sent_bubbles or photo_sent_path:
                self.store.record_turn_outcome(
                    wxid=wxid,
                    decision_id=did,
                    direction="out_twin",
                    trigger_type=trigger_type,
                    strategy=plan["strategy"],
                    model_used=model_used,
                    tactics=[f"{x['book']}·{x['section']}" for x in book_passages],
                    relation_type=rel,
                    heat_before=int(c.get("heat_score", 50)),
                )
            if is_proactive and (sent_bubbles or photo_sent_path):
                self.store.bump_unanswered_proactive(wxid)

            return {
                "status": "sent",
                "decision_id": did,
                "model_used": model_used,
                "latency_ms": latency_ms,
                "strategy": plan["strategy"],
                "tactical_cards": [f"{x['book']}·{x['section']}" for x in book_passages],
                "sent_bubbles": sent_bubbles,
                "photo_sent": photo_sent_path,
                "decisions_count": len(decision_items),
                "decision_items": decision_items,
                "plan": plan,
            }
        finally:
            self.store.release_send_lease(wxid, lease)

    def backfill_contact_facts(self, wxid: str) -> dict[str, Any]:
        c = self.store.get_contact(wxid)
        if not c:
            return {"ok": False, "error": "contact_not_found"}
        depth = int(self.cfg.get("advisor", "backfill_history", 400))
        for r in self.transport.fetch_recent(wxid, limit=depth):
            mtype = str(r.get("type") or "文本")
            parsed = parse_rich_message(str(r.get("content") or ""), mtype)
            if parsed.get("is_recalled") or mtype == "系统消息":
                continue
            self.store.record_message(
                wxid=wxid,
                direction="out_owner" if r.get("sender_username") == self.transport.self_wxid else "in",
                content=str(parsed.get("text") or ""),
                msg_type=mtype,
                local_id=int(r.get("local_id") or 0),
                sort_seq=int(r.get("sort_seq") or 0),
                created_at=float(r.get("create_time") or time.time()),
                is_history=True,
                quote_summary=str(parsed.get("quote_summary") or ""),
            )
        thread = self.store.get_thread_messages(wxid, limit=depth)
        if not thread:
            return {"ok": False, "error": "暂无历史聊天记录可抽取"}
        try:
            obj, model_used, _ = self.llm.call_json(build_facts_extract_prompt(c["label"], thread))
        except LLMExhaustedError as e:
            return {"ok": False, "error": str(e)}
        facts = [str(x).strip() for x in (obj.get("facts") or []) if str(x).strip()]
        if facts:
            self.store.apply_profile_patch(wxid=wxid, patch={"add_preferences": facts})
        return {"ok": True, "facts": facts, "model_used": model_used}

    def answer_missing_fact_and_resume(self, alert_id: int, fact_answer: str) -> dict[str, Any]:
        alert = self.store.get_alert(alert_id)
        if not alert:
            return {"status": "error", "error": "alert_not_found"}
        self.store.append_fact(fact_answer)
        self.store.resolve_alert(alert_id, f"已补入事实库：{fact_answer}", mark_intervened=True)
        msgs = [{"msg_type": "文本", "content": alert.get("trigger_messages") or ""}]
        return self.process_contact_turn(wxid=alert["wxid"], trigger_type="fact_resume", batch_messages=msgs, send_immediately=True)

    def run_daily_review(self) -> dict[str, Any]:
        overview = self.store.get_advisor_overview()
        if not overview:
            return {"status": "empty"}
        msgs = build_review_prompt(overview)
        plan, model_used, latency_ms = self.llm.call_json(msgs)
        raw_adjs = plan.get("adjustments")
        adjs: list[Any] = raw_adjs if isinstance(raw_adjs, list) else []
        items = [f"全局复盘({len(overview)}人)"]
        for a in adjs:
            if not isinstance(a, dict) or not a.get("wxid"):
                continue
            c = self.store.get_contact(a["wxid"])
            if not c or c["stopped"]:
                continue
            h = float(a.get("next_proactive_hours") or 36)
            self.store.apply_profile_patch(
                wxid=a["wxid"],
                patch={"assessment": str(a.get("assessment") or c["assessment"])},
                zone=str(a.get("zone") or c["zone"]),
                tier=str(a.get("tier") or c["tier"]),
                next_proactive_at=time.time() + h * 3600,
            )
            items.append(f"{c['label']}->{a.get('tier')}")
        self.store.record_decision(
            trigger_type="daily_review",
            target_wxid="*",
            target_label="全员横向复盘",
            inbound_msg_count=0,
            model_used=model_used,
            latency_ms=latency_ms,
            decision_items=items,
            strategy="横向校准",
            raw_obj=plan,
        )
        self.store.set_kv("last_review_day", time.strftime("%Y-%m-%d"))
        return {"status": "ok", "summary": plan.get("summary", ""), "adjustments": len(adjs)}

    # ---------------- 常驻主循环 ----------------
    def tick(self) -> None:
        self.poll_once()
        if self.store.mode == "confirm":
            return
        self.llm.maybe_probe_failed_channels()
        ready, _ = self.check_ready_to_chat()
        if not ready or not self.store.auto_enabled or self.is_quiet_hours():
            return

        now = time.time()
        due_batches: list[PendingBatch] = []
        with self._lock:
            for wxid, pb in list(self.pending.items()):
                if now >= pb.due_at and wxid not in self._inflight:
                    due_batches.append(self.pending.pop(wxid))
                    self.store.mark_batch_processing(wxid)
        for pb in due_batches:
            res = self.process_contact_turn(pb.wxid, trigger_type="inbound_batch", batch_messages=pb.messages)
            if res.get("status") in ("api_failure", "busy", "send_failed"):
                re_due = now + 60.0
                pb.due_at = re_due
                pb.status = "waiting"
                with self._lock:
                    self.pending[pb.wxid] = pb
                self.store.requeue_pending_batch(pb.wxid, re_due)
            else:
                self.store.complete_pending_batch(pb.wxid, max_seq=pb.max_seq)

        t = time.localtime(now)
        today = time.strftime("%Y-%m-%d", t)
        if t.tm_hour >= int(self.cfg.get("advisor", "review_hour", 10)) and self.store.get_kv("last_review_day") != today:
            if len(self.store.list_contacts_light()) >= 2:
                try:
                    self.run_daily_review()
                except Exception as e:  # noqa: BLE001
                    log.warning("每日复盘异常: %s", e)
            else:
                self.store.set_kv("last_review_day", today)

        lt_cap = self.store.get_live_tuning().get("max_daily_proactive_global")
        daily_cap = int(lt_cap if lt_cap is not None else self.cfg.get("advisor", "max_daily_proactive_global", 6))
        if self.store.proactive_count_today_global() >= daily_cap:
            return

        contacts = self.store.list_contacts()
        msg_map = self.store.get_recent_messages_by_contacts([c["wxid"] for c in contacts], limit_per_contact=10)
        candidates: list[tuple[int, int, float, str]] = []
        for c in contacts:
            wxid = c["wxid"]
            if wxid in self.pending or wxid in self._inflight:
                continue
            if float(c["takeover_until"] or 0) > now:
                continue
            t_msgs = msg_map.get(wxid, [])
            allowed, _reason = can_auto_proactive(c, t_msgs, now)
            if not allowed:
                continue
            due_loop = any(
                (not lp.get("done")) and lp.get("due_date") and lp["due_date"] <= today
                for lp in (c.get("open_loops") or [])
            )
            if not due_loop and float(c["next_proactive_at"] or 0) > now:
                continue
            candidates.append((1 if due_loop else 0, int(c.get("heat_score", 50)), -float(c.get("last_outbound_at") or 0), wxid))

        if candidates:
            candidates.sort(reverse=True)
            best_wxid = candidates[0][3]
            self.process_contact_turn(best_wxid, trigger_type="proactive", batch_messages=[])

    def start_background(self) -> None:
        if self._worker_thread and self._worker_thread.is_alive():
            return
        self._stop_evt.clear()
        interval = max(1.0, float(self.cfg.get("wechat", "poll_interval", 2.0)))

        def _loop() -> None:
            while not self._stop_evt.is_set():
                try:
                    self.tick()
                except Exception:
                    log.exception("主循环单轮异常")
                self._stop_evt.wait(interval)

        self._worker_thread = threading.Thread(target=_loop, name="twin-daemon", daemon=True)
        self._worker_thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        if self._worker_thread:
            self._worker_thread.join(timeout=4.0)
