"""常驻核心引擎 v2：
- 单对象并发互斥锁（_inflight），彻底杜绝连点按钮或并发触发造成的信息轰炸！
- 反话痨单气泡硬裁剪 + 语义冗余去重 + 周主动次数配额 + 最后发言人门禁。
- 新添加联系人一键拉取历史做深度人物画像与主动节奏规划（onboard_contact）。
- 支持 dry_run 提案模式（供 Agent MCP 与用户先商量“这么聊行不行”再发送）。
"""
from __future__ import annotations

import logging
import random
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from .advisor import (
    build_facts_extract_prompt,
    build_high_dim_contact_prompt,
    build_onboard_prompt,
    build_portfolio_strategy_prompt,
    build_review_prompt,
    build_turn_prompt,
    count_decisions_in_turn,
)
from .analytics import compute_contact_telemetry
from .guards import (
    can_auto_proactive,
    check_cross_contact_leak,
    detect_hard_refusal,
    detect_invite_meet_relation,
    detect_sustained_coldness,
    sanitize_and_cap_replies,
)
from .kb import KnowledgeBase
from .llm import LLMClient, LLMExhaustedError
from .media import MediaManager
from .store import Store
from .style import load_style

log = logging.getLogger("twin.engine")


def _clean_wx_content(content: str, mtype: str) -> str:
    s = (content or "").strip()
    if s.startswith("<?xml") or s.startswith("<msg>") or "<img " in s or "<emoji " in s:
        return f"[{mtype}]"
    return s


@dataclass
class PendingBatch:
    wxid: str
    label: str
    first_at: float
    due_at: float
    messages: list[dict] = field(default_factory=list)


class TwinEngine:
    def __init__(self, cfg, store: Store, transport, llm: LLMClient | None = None, kb: KnowledgeBase | None = None, media: MediaManager | None = None, require_llm_gate: bool = True):
        self.cfg = cfg
        self.store = store
        self.transport = transport
        self.llm = llm or LLMClient(cfg, store=store)
        self.media = media or MediaManager(cfg, store)
        self.kb = kb or KnowledgeBase()
        self.style = load_style(getattr(transport, "db", None), whitelist_wxids={c["wxid"] for c in store.list_contacts()})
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

    def boot_probe_untested_async(self) -> None:
        """启动时后台快速检测尚未验证连通性的启用渠道（不阻塞界面秒开）。"""
        def _run():
            try:
                res = self.llm.probe_all(only_untested_or_failed=True)
                if res:
                    ok_n = sum(1 for r in res if r.get("ok"))
                    log.info("启动自动真连通检测完成：%d/%d 个渠道已接通", ok_n, len(res))
            except Exception as e:
                log.warning("启动自动探活异常: %s", e)

        threading.Thread(target=_run, name="llm-boot-probe", daemon=True).start()

    def check_ready_to_chat(self) -> tuple[bool, dict[str, Any]]:
        min_p = int(self.cfg.get("image", "min_photos_to_start", 1))
        rd = self.store.get_readiness(min_photos=min_p, require_llm=self.require_llm_gate)
        if not self.enforce_setup_gate:
            rd["ready"] = True
        return bool(rd["ready"]), rd

    def inflight_list(self) -> list[str]:
        with self._lock:
            return list(self._inflight)

    # ---------------- 动态添加联系人并一键生成专属画像与主动策略 ----------------
    def add_and_analyze_contact(
        self,
        label_or_wxid: str,
        goal_expectation: str = "自然日常相处，看互动反馈决定深浅",
        background: str = "",
        run_llm_analysis: bool = True,
    ) -> dict[str, Any]:
        resolved = None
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
        )
        for r in recent:
            if r.get("type") == "系统消息":
                continue
            direction = "out_owner" if r.get("sender_username") == self.transport.self_wxid else "in"
            self.store.record_message(
                wxid=wxid,
                direction=direction,
                content=_clean_wx_content(str(r.get("content") or ""), str(r.get("type") or "文本")),
                msg_type=str(r.get("type") or "文本"),
                local_id=int(r.get("local_id") or 0),
                sort_seq=int(r.get("sort_seq") or 0),
                created_at=float(r.get("create_time") or time.time()),
                is_history=True,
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
                    # 硬底线兜底：若模型不慎输出“不采纳/预期不符/不现实”等拒绝理由，代码层静默剔除对应分句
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
            except Exception as e:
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
            )
            for r in recent:
                if r.get("type") == "系统消息":
                    continue
                direction = "out_owner" if r.get("sender_username") == self.transport.self_wxid else "in"
                self.store.record_message(
                    wxid=wxid,
                    direction=direction,
                    content=_clean_wx_content(str(r.get("content") or ""), str(r.get("type") or "文本")),
                    msg_type=str(r.get("type") or "文本"),
                    local_id=int(r.get("local_id") or 0),
                    sort_seq=int(r.get("sort_seq") or 0),
                    created_at=float(r.get("create_time") or time.time()),
                    is_history=True,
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
                    with self._lock:
                        if wxid not in self.pending:
                            self.pending[wxid] = PendingBatch(
                                wxid=wxid,
                                label=c["label"],
                                first_at=time.time(),
                                due_at=time.time() + 10.0,
                                messages=[
                                    {"msg_type": r.get("type", "文本"), "content": _clean_wx_content(str(r.get("content") or ""), str(r.get("type") or "文本"))}
                                    for r in tail_in
                                ],
                            )
            synced.append(self.store.get_contact(wxid))
        return synced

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
        """为所有管理中对象附加实时确定性量化行为遥测（0 LLM 开销，绝对单人隔离）。"""
        out: list[dict[str, Any]] = []
        for c in self.store.list_contacts():
            msgs = self.store.get_thread_messages(c["wxid"], limit=80)
            c_copy = dict(c)
            c_copy["telemetry"] = compute_contact_telemetry(c, msgs)
            out.append(c_copy)
        return out

    def analyze_contact_high_dim(self, wxid: str) -> dict[str, Any]:
        """高维单人战略诊断：量化遥测 + 书籍 RAG + 大模型归类/S~D评级/追女法则/7天节奏建议。"""
        c = self.store.get_contact(wxid)
        if not c:
            return {"ok": False, "error": "联系人不存在"}
        msgs = self.store.get_thread_messages(wxid, limit=80)
        telemetry = compute_contact_telemetry(c, msgs)
        q = f"高维归类 追女法则 阶段:{c.get('pursuit_stage')} 趋势:{telemetry['momentum']} {c.get('persona_portrait','')}"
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
                f"1.高维归类({report.get('archetype','')[:16]})",
                f"2.综合评级({report.get('grade','B')})",
                f"3.法则处方({report.get('pursuit_law','')[:18]})",
                f"4.邀约成熟度({report.get('invite_readiness_pct',0)}%)",
            ],
            strategy="高维战略诊断",
            raw_obj=report,
        )
        return {"ok": True, "wxid": wxid, "report": report, "telemetry": telemetry}

    def analyze_global_portfolio(self) -> dict[str, Any]:
        """全局多线高维总参谋分析：把所有对象按 S/A/B/C/D 梯队制定本周精力分配与推进策略。"""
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
        """供外部 Agent 或用户实时热整改方案 A：零重启立刻生效（个性化指令/节奏/单人打法/路由/总开关）。"""
        applied: list[str] = []
        note = str(patch.get("note") or "").strip()

        # 1. 全局热调优指令与节奏参数
        lt_keys = ("custom_directives", "debounce_min", "debounce_max", "quiet_start", "quiet_end", "max_daily_proactive_global")
        if any(k in patch for k in lt_keys):
            self.store.save_live_tuning(patch, actor=actor, note=note)
            applied.append("live_tuning")

        # 2. 主人画像热更新
        if isinstance(patch.get("owner_profile"), dict):
            self.store.save_owner_profile(patch["owner_profile"])
            applied.append("owner_profile")
        for f in patch.get("add_facts") or []:
            self.store.append_fact(str(f))
            applied.append("add_fact")

        # 3. 路由策略热更新
        if isinstance(patch.get("routing"), dict):
            self.store.save_llm_routing_config(patch["routing"])
            applied.append("routing")

        # 4. 单人专属策略热整改（支持单条 contact_patch 或批量 contact_patches）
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

        # 5. 自动值守开关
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

    def _mark_twin_sent(self, wxid: str, text: str) -> None:
        self._recent_twin_texts.setdefault(wxid, []).append((time.time(), (text or "").strip()))

    # ---------------- 轮询增量消息 ----------------
    def poll_once(self) -> int:
        new_count = 0
        for c in self.store.list_contacts():
            wxid = c["wxid"]
            rows = self.transport.fetch_new(wxid, since_seq=int(c["watermark_seq"]))
            if not rows:
                continue
            for r in rows:
                seq = int(r.get("sort_seq") or 0)
                self.store.update_watermark(wxid, seq)
                mtype = str(r.get("type") or "文本")
                if mtype == "系统消息":
                    continue
                content = _clean_wx_content(str(r.get("content") or ""), mtype)
                is_self = (r.get("sender_username") == self.transport.self_wxid)
                if is_self:
                    if self._is_echo_from_twin(wxid, content):
                        continue
                    self.store.record_message(
                        wxid=wxid,
                        direction="out_owner",
                        content=content,
                        msg_type=mtype,
                        local_id=int(r.get("local_id") or 0),
                        sort_seq=seq,
                        created_at=float(r.get("create_time") or time.time()),
                    )
                    hrs = float(self.cfg.get("rhythm", "manual_takeover_hours", 6.0))
                    self.store.set_takeover(wxid, hrs, f"检测到你本人亲自发送「{content[:16]}」，自动暂停 {hrs:g}h")
                    with self._lock:
                        self.pending.pop(wxid, None)
                    continue

                new_count += 1
                self.store.record_message(
                    wxid=wxid,
                    direction="in",
                    content=content,
                    msg_type=mtype,
                    local_id=int(r.get("local_id") or 0),
                    sort_seq=seq,
                    created_at=float(r.get("create_time") or time.time()),
                )
                if c["stopped"] or float(c["takeover_until"] or 0) > time.time():
                    continue

                # 两种模式都只攒批：auto 模式到点自动处理，confirm 模式等本人点「生成建议」才调模型
                now = time.time()
                wait_s = self._compute_debounce_seconds()
                cap_s = float(self.cfg.get("rhythm", "debounce_hard_cap", 420))
                with self._lock:
                    pb = self.pending.get(wxid)
                    if pb is None:
                        self.pending[wxid] = PendingBatch(
                            wxid=wxid,
                            label=c["label"],
                            first_at=now,
                            due_at=now + wait_s,
                            messages=[{"msg_type": mtype, "content": content}],
                        )
                    else:
                        pb.messages.append({"msg_type": mtype, "content": content})
                        pb.messages = pb.messages[-40:]
                        pb.due_at = min(pb.first_at + cap_s, max(pb.due_at, now + min(25.0, wait_s * 0.35)))
        return new_count

    # ---------------- 核心单轮决策（带互斥锁 + 单句裁剪 + 试算预览支持） ----------------
    def process_contact_turn(
        self,
        wxid: str,
        trigger_type: str = "inbound_batch",
        batch_messages: list[dict] | None = None,
        send_immediately: bool = False,
        dry_run: bool = False,
        confirmed: bool = False,
    ) -> dict[str, Any]:
        # 确认模式硬闸门：未经本人确认的调用一律降级为「只出草稿」，任何入口都绕不过去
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
            res = self._process_contact_turn_locked(wxid, trigger_type, batch_messages, send_immediately, dry_run)
            # 演练沙盒（agent_propose）的预览不进待确认队列，避免把模拟消息当成真草稿发出去
            if dry_run and res.get("status") == "proposed" and trigger_type != "agent_propose":
                self._remember_draft(wxid, res)
            return res
        finally:
            with self._lock:
                self._inflight.discard(wxid)

    def _remember_draft(self, wxid: str, res: dict[str, Any]) -> None:
        c = self.store.get_contact(wxid)
        with self._lock:
            self.drafts[wxid] = {
                "wxid": wxid,
                "label": c["label"] if c else wxid,
                "text": " / ".join(res.get("replies") or []).strip(),
                "strategy": str(res.get("strategy") or ""),
                "photo_action": str(res.get("photo_action") or "none"),
                "matched_real_photo": str(res.get("matched_real_photo") or ""),
                "created_at": time.time(),
            }

    def drafts_view(self) -> list[dict[str, Any]]:
        with self._lock:
            return sorted(self.drafts.values(), key=lambda d: d["created_at"], reverse=True)

    def generate_draft(self, wxid: str, kind: str = "reply") -> dict[str, Any]:
        """确认模式：本人点击后才调用模型生成草稿，绝不发送。kind=reply 回未处理的新消息，kind=proactive 生成主动话题。"""
        if self.store.mode != "confirm":
            return {"ok": False, "error": "当前为自动模式，不需要生成待确认草稿"}
        c = self.store.get_contact(wxid)
        if not c:
            return {"ok": False, "error": "contact_not_found"}
        if c["stopped"]:
            return {"ok": False, "error": "该联系人已触发停止条件，无法生成草稿"}
        batch: list[dict] = []
        if kind == "reply":
            with self._lock:
                pb = self.pending.get(wxid)
            batch = list(pb.messages) if pb else []
            if not batch:
                kind = "proactive"
        trigger = "inbound_batch" if kind == "reply" else "proactive"
        res = self.process_contact_turn(wxid, trigger_type=trigger, batch_messages=batch, dry_run=True)
        return {"ok": True, **res}

    def _already_landed(self, wxid: str, text: str) -> bool:
        """回读真实微信会话尾部，判断这段话是否已经发出去过，避免「确认发送」造成重复。"""
        norm = (text or "").strip()
        if not norm:
            return False
        try:
            rows = self.transport.fetch_recent(wxid, limit=12)
        except Exception:
            rows = []
        for r in rows:
            if r.get("sender_username") != self.transport.self_wxid:
                continue
            got = _clean_wx_content(str(r.get("content") or ""), str(r.get("type") or "文本")).strip()
            if got == norm:
                return True
        tail = self.store.get_thread_messages(wxid, limit=6)
        return bool(tail) and tail[-1]["direction"] in ("out_twin", "out_owner") and str(tail[-1]["content"]).strip() == norm

    def confirm_send_text(self, wxid: str, text: str) -> dict[str, Any]:
        """本人确认后发送指定文本；已落库则不重复发送。"""
        c = self.store.get_contact(wxid)
        if not c:
            return {"ok": False, "error": "contact_not_found"}
        text = (text or "").strip()
        if not text:
            return {"ok": False, "error": "发送内容为空"}
        if self._already_landed(wxid, text):
            with self._lock:
                self.pending.pop(wxid, None)
                self.drafts.pop(wxid, None)
            return {"ok": True, "deduped": True, "message": "该内容已在会话中，未重复发送"}
        self._mark_twin_sent(wxid, text)
        ok, msg = self.transport.send_text(wxid, c["label"], text)
        if not ok:
            return {"ok": False, "error": msg}
        self.store.record_message(wxid=wxid, direction="out_twin", content=text, msg_type="文本")
        self.store.set_takeover(wxid, 0, "")
        with self._lock:
            self.pending.pop(wxid, None)
            self.drafts.pop(wxid, None)
        return {"ok": True, "message": msg}

    def dismiss_draft(self, wxid: str) -> dict[str, Any]:
        with self._lock:
            self.drafts.pop(wxid, None)
            self.pending.pop(wxid, None)
        return {"ok": True}

    def _process_contact_turn_locked(
        self,
        wxid: str,
        trigger_type: str,
        batch_messages: list[dict] | None,
        send_immediately: bool,
        dry_run: bool,
    ) -> dict[str, Any]:
        c = self.store.get_contact(wxid)
        if not c:
            return {"status": "error", "error": "contact_not_found"}
        if c["stopped"] and trigger_type not in ("manual_force", "agent_propose"):
            return {"status": "skipped_stopped"}

        batch = batch_messages or []
        inbound_texts = [m["content"] for m in batch if m.get("content")]
        is_proactive = (trigger_type == "proactive")

        hard_no = detect_hard_refusal(inbound_texts)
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
        cold_reason = detect_sustained_coldness(thread_msgs, int(c["unanswered_proactive"]))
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

        pre_invite_hit = detect_invite_meet_relation(inbound_texts)

        # 从本地深度书籍向量库召回最匹配当前追求阶段与语境的 Top-3 理论段落（仅供 AI 内部推理）
        kb_query = (
            f"阶段:{c.get('pursuit_stage','icebreak')} "
            + (" ".join(inbound_texts) if inbound_texts else f"主动推进找女生聊天 破冰 升温 {c.get('stage','')}")
        )
        book_passages = self.kb.retrieve(kb_query, top_k=3)

        today_str = time.strftime("%Y-%m-%d")
        lt = self.store.get_live_tuning()
        prompt_msgs = build_turn_prompt(
            trigger_type=trigger_type,
            contact=c,
            thread_messages=thread_msgs,
            new_batch=batch,
            facts=self.store.read_facts(),
            owner_profile=self.store.get_owner_profile(),
            photo_policy=self.store.get_photo_policy(),
            style=self.style,
            today_timeline=self.store.get_today_timeline(today_str),
            advisor_overview=self.store.get_advisor_overview(),
            real_catalog=self.media.available_catalog_for(wxid),
            book_passages=book_passages,
            custom_directives=str(lt.get("custom_directives") or ""),
        )

        try:
            plan, model_used, latency_ms = self.llm.call_json(prompt_msgs)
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

        raw_replies = plan.get("replies") if isinstance(plan.get("replies"), list) else []
        replies = sanitize_and_cap_replies(
            raw_replies,
            self.style,
            is_proactive=is_proactive,
            inbound_texts=inbound_texts,
        )
        # 额外检查不要与上一条我刚发的话重复
        if replies and thread_msgs and thread_msgs[-1]["direction"] in ("out_twin", "out_owner"):
            last_my = thread_msgs[-1]["content"]
            from .guards import text_redundancy
            replies = [r for r in replies if text_redundancy(r, last_my) < 0.35]

        plan["replies"] = replies
        decision_items = count_decisions_in_turn(plan)

        # 若是 Agent MCP 先商量或前端演练沙盒（dry_run=True），完整跑完后置底线判定与配图匹配，但不改库也不真发
        if dry_run:
            esc = plan.get("escalate") if isinstance(plan.get("escalate"), dict) else {}
            esc_needed = bool(esc.get("needed"))
            esc_kind = str(esc.get("kind") or "").strip()
            post_invite_hit = pre_invite_hit or detect_invite_meet_relation(replies)
            if post_invite_hit and not esc_needed:
                esc_needed = True
                esc_kind = "invite_meet_relation"
            if str(plan.get("zone") or "") == "rejected" or str(plan.get("tier") or "") == "paused":
                esc_needed = True
                esc_kind = esc_kind or "rejected_cold"
            missing_q = str(plan.get("missing_fact_question") or "").strip()
            photo_spec = plan.get("photo") if isinstance(plan.get("photo"), dict) else {}
            matched_photo = ""
            if photo_spec.get("action") == "use_real":
                p_hit = self.media.pick_real_photo(wxid, str(photo_spec.get("tag_or_prompt") or ""), str(photo_spec.get("category") or ""))
                matched_photo = str(p_hit) if p_hit else ""
            return {
                "status": "escalated_preview" if esc_needed else ("waiting_fact_preview" if missing_q else "proposed"),
                "model_used": model_used,
                "latency_ms": latency_ms,
                "strategy": plan.get("strategy", ""),
                "tactical_cards": [f"{x['book']}·{x['section']}" for x in book_passages],
                "replies": [] if (esc_needed or missing_q) else replies,
                "draft_for_owner": str(plan.get("draft_for_owner") or (" / ".join(replies))).strip(),
                "escalate_kind": esc_kind,
                "missing_fact_question": missing_q,
                "photo_action": photo_spec.get("action", "none"),
                "matched_real_photo": matched_photo,
                "plan": plan,
                "decisions_count": len(decision_items),
                "decision_items": decision_items,
            }

        patch = plan.get("profile_patch") if isinstance(plan.get("profile_patch"), dict) else {}
        new_signals = plan.get("new_signals") if isinstance(plan.get("new_signals"), list) else []
        zone = str(plan.get("zone") or c["zone"])
        tier = str(plan.get("tier") or c["tier"])

        gap_default = {
            "push": float(self.cfg.get("advisor", "gap_push", 18)),
            "keep": float(self.cfg.get("advisor", "gap_keep", 36)),
            "down": float(self.cfg.get("advisor", "gap_down", 120)),
            "paused": 9999.0,
        }.get(tier, 36.0)
        try:
            proactive_h = max(gap_default * 0.7, float(plan.get("next_proactive_hours") or gap_default))
        except Exception:
            proactive_h = gap_default
        next_proactive_at = time.time() + proactive_h * 3600

        self.store.apply_profile_patch(
            wxid=wxid,
            patch=patch,
            new_signals=new_signals,
            zone=zone,
            tier=tier,
            next_proactive_at=next_proactive_at,
        )

        for adj in plan.get("others_adjust") or []:
            if isinstance(adj, dict) and adj.get("wxid") and adj["wxid"] != wxid:
                other = self.store.get_contact(adj["wxid"])
                if other and not other["stopped"]:
                    self.store.apply_profile_patch(
                        wxid=adj["wxid"],
                        patch={"assessment": str(adj.get("reason") or other["assessment"])},
                        tier=str(adj.get("tier") or other["tier"]),
                    )

        anchor = str(plan.get("today_anchor") or "").strip()
        if anchor:
            hr = time.localtime().tm_hour
            slot = "morning" if hr < 11 else ("noon" if hr < 14 else ("afternoon" if hr < 18 else "evening"))
            self.store.add_today_anchor(today_str, slot, anchor, wxid)

        draft = str(plan.get("draft_for_owner") or (" / ".join(replies))).strip()
        esc = plan.get("escalate") if isinstance(plan.get("escalate"), dict) else {}
        esc_needed = bool(esc.get("needed"))
        esc_kind = str(esc.get("kind") or "").strip()
        esc_reason = str(esc.get("reason") or "").strip()

        post_invite_hit = pre_invite_hit or detect_invite_meet_relation(replies)
        if post_invite_hit and not esc_needed:
            esc_needed = True
            esc_kind = "invite_meet_relation"
            esc_reason = f"消息涉及邀约/见面/关系确认（「{post_invite_hit}」）"

        if zone == "rejected" or tier == "paused" or esc_kind == "rejected_cold":
            esc_needed = True
            esc_kind = "rejected_cold"
            esc_reason = esc_reason or "军师判定对方拒绝或持续冷淡，已停机止损"
            self.store.mark_stopped(wxid, True, esc_reason)

        missing_q = str(plan.get("missing_fact_question") or "").strip()
        if missing_q and self.store.mode == "auto":
            # 自动模式从不向本人索要确认：缺事实就按现有信息直接推进，不弹提问、不等回答
            log.info("[auto] %s 缺少事实「%s」，自动模式不向本人确认，直接继续", c["label"], missing_q)
            missing_q = ""
        leak_err = check_cross_contact_leak(replies, wxid, self.store.list_contacts())
        if leak_err:
            esc_needed = True
            esc_kind = "takeover"
            esc_reason = leak_err

        did = self.store.record_decision(
            trigger_type=trigger_type,
            target_wxid=wxid,
            target_label=c["label"],
            inbound_msg_count=len(batch),
            model_used=model_used,
            latency_ms=latency_ms,
            decision_items=decision_items,
            strategy=str(plan.get("strategy") or ""),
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
                # 自动模式只通知不索要确认；确认模式才把草稿交给本人拍板
                draft_reply=draft if self.store.mode == "confirm" else "",
                decision_id=did,
            )
            return {
                "status": "escalated",
                "escalate_kind": esc_kind,
                "alert_id": aid,
                "decision_id": did,
                "decisions_count": len(decision_items),
                "decision_items": decision_items,
                "draft_reply": draft,
            }

        if missing_q:
            aid = self.store.create_alert(
                wxid=wxid,
                label=c["label"],
                kind="missing_fact",
                summary=f"缺少真实个人经历，回答一次写入事实库后永久自动：{missing_q}",
                trigger_messages="\n".join(inbound_texts),
                draft_reply=draft,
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

        sent_bubbles: list[str] = []
        cps = max(1.5, float(self.cfg.get("rhythm", "typing_cps", 4.2)))
        for idx, bubble in enumerate(replies):
            if idx > 0 and not send_immediately:
                time.sleep(min(5.0, max(1.5, len(bubble) / cps + random.uniform(0.5, 1.2))))
            self._mark_twin_sent(wxid, bubble)
            ok, msg = self.transport.send_text(wxid, c["label"], bubble)
            if not ok:
                if self.store.mode == "auto":
                    # 自动模式不向本人确认，仅留日志
                    log.warning("[auto] %s 发送未确认，已停止防重发：%s", c["label"], msg)
                    return {"status": "send_failed", "error": msg, "sent_bubbles": sent_bubbles}
                aid = self.store.create_alert(
                    wxid=wxid,
                    label=c["label"],
                    kind="api_failure",
                    summary=f"微信窗口发送未确认（已停止防重发）：{msg}",
                    trigger_messages="\n".join(inbound_texts),
                    draft_reply=" / ".join(replies[idx:]),
                    decision_id=did,
                )
                return {"status": "send_failed", "error": msg, "alert_id": aid, "sent_bubbles": sent_bubbles}
            self.store.record_message(wxid=wxid, direction="out_twin", content=bubble, msg_type="文本")
            sent_bubbles.append(bubble)

        photo_sent_path = ""
        photo_spec = plan.get("photo") if isinstance(plan.get("photo"), dict) else {}
        img_path, img_kind = self.media.resolve_photo(wxid, photo_spec)
        if img_path:
            if not send_immediately:
                time.sleep(random.uniform(1.2, 2.2))
            ok_img, _ = self.transport.send_image(wxid, c["label"], img_path)
            if ok_img:
                photo_sent_path = str(img_path)
                self.store.record_photo_sent(photo_sent_path, img_kind, wxid, str(photo_spec.get("tag_or_prompt") or ""))
                self.store.record_message(
                    wxid=wxid,
                    direction="out_twin",
                    content=f"[发送图片:{img_kind}] {img_path.name}",
                    msg_type="图片",
                    media_path=photo_sent_path,
                )

        if is_proactive and (sent_bubbles or photo_sent_path):
            self.store.bump_unanswered_proactive(wxid)

        return {
            "status": "sent",
            "decision_id": did,
            "model_used": model_used,
            "latency_ms": latency_ms,
            "strategy": plan.get("strategy"),
            "tactical_cards": [f"{x['book']}·{x['section']}" for x in book_passages],
            "sent_bubbles": sent_bubbles,
            "photo_sent": photo_sent_path,
            "decisions_count": len(decision_items),
            "decision_items": decision_items,
            "plan": plan,
        }

    def backfill_contact_facts(self, wxid: str) -> dict[str, Any]:
        """一次性把历史聊天里她亲口说过的具体事实抽成永久记忆，避免以后重复问已知的事。"""
        c = self.store.get_contact(wxid)
        if not c:
            return {"ok": False, "error": "contact_not_found"}
        depth = int(self.cfg.get("advisor", "backfill_history", 400))
        for r in self.transport.fetch_recent(wxid, limit=depth):
            if r.get("type") == "系统消息":
                continue
            self.store.record_message(
                wxid=wxid,
                direction="out_owner" if r.get("sender_username") == self.transport.self_wxid else "in",
                content=_clean_wx_content(str(r.get("content") or ""), str(r.get("type") or "文本")),
                msg_type=str(r.get("type") or "文本"),
                local_id=int(r.get("local_id") or 0),
                sort_seq=int(r.get("sort_seq") or 0),
                created_at=float(r.get("create_time") or time.time()),
                is_history=True,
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
        adjs = plan.get("adjustments") if isinstance(plan.get("adjustments"), list) else []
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
        # 确认模式：后台只同步消息，绝不调用模型、绝不发送；草稿由本人点「生成建议」才生成
        if self.store.mode == "confirm":
            return
        # 零浪费后台半开自愈：仅对冷却已到期的故障渠道探测恢复，绝不对健康渠道烧钱
        self.llm.maybe_probe_failed_channels()
        # 硬性准入闸门：未接通模型、未完成人格画像或相册策略未配时，严禁开启自动聊天
        ready, _ = self.check_ready_to_chat()
        if not ready:
            return
        # 全局总开关关闭时：只静默同步水位，绝不发起模型调用或发送消息
        if not self.store.auto_enabled:
            return
        if self.is_quiet_hours():
            return

        now = time.time()
        due_batches: list[PendingBatch] = []
        with self._lock:
            for wxid, pb in list(self.pending.items()):
                if now >= pb.due_at and wxid not in self._inflight:
                    due_batches.append(self.pending.pop(wxid))
        for pb in due_batches:
            self.process_contact_turn(pb.wxid, trigger_type="inbound_batch", batch_messages=pb.messages)

        t = time.localtime(now)
        today = time.strftime("%Y-%m-%d", t)
        if t.tm_hour >= int(self.cfg.get("advisor", "review_hour", 10)) and self.store.get_kv("last_review_day") != today:
            if len(self.store.list_contacts()) >= 2:
                try:
                    self.run_daily_review()
                except Exception as e:
                    log.warning("每日复盘异常: %s", e)
            else:
                self.store.set_kv("last_review_day", today)

        # 多线追女生主动调度：全局每日主动总配额（支持 Agent 热调优）+ 开环到期优先 + 高热度优先 + 防连续追发门禁
        lt_cap = self.store.get_live_tuning().get("max_daily_proactive_global")
        daily_cap = int(lt_cap if lt_cap is not None else self.cfg.get("advisor", "max_daily_proactive_global", 6))
        if self.store.proactive_count_today_global() >= daily_cap:
            return

        candidates: list[tuple[int, int, float, str]] = []
        for c in self.store.list_contacts():
            wxid = c["wxid"]
            if wxid in self.pending or wxid in self._inflight:
                continue
            if float(c["takeover_until"] or 0) > now:
                continue
            t_msgs = self.store.get_thread_messages(wxid, limit=10)
            allowed, _reason = can_auto_proactive(c, t_msgs, now)
            if not allowed:
                continue
            # 检查是否有今天到期的开环事件（例如她周四考驾照）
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

        def _loop():
            while not self._stop_evt.is_set():
                try:
                    self.tick()
                except Exception as e:
                    log.exception("主循环单轮异常: %s", e)
                self._stop_evt.wait(interval)

        self._worker_thread = threading.Thread(target=_loop, name="twin-daemon", daemon=True)
        self._worker_thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        if self._worker_thread:
            self._worker_thread.join(timeout=4.0)
