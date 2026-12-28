"""方案 B · 纯原生零-LLM stdio MCP Server (v0.5.0) + 方案 A 实时热整改控制面：
- 100% 复用宿主 Agent（Claude / Gemini / Cursor / Codex / Antigravity）自己的大模型，**零外部 API Key、零双份 Token 消耗**！
- 支持直接实时访问正在运行的方案 A（HTTP 控制面 + 共享 SQLite 双通道），让 Agent 按用户反馈对方案 A 进行**零重启实时自动化个性化整改**（热改个性化指令、节奏参数、单人推进打法、增补知识库向量、全局高维诊断）。

启动命令：python -m twin mcp
"""
from __future__ import annotations

import io
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .analytics import compute_contact_telemetry
from .config import DATA, load
from .engine import TwinEngine
from .guards import (
    can_auto_proactive,
    check_cross_contact_leak,
    detect_hard_refusal,
    detect_invite_meet_relation,
    detect_sustained_coldness,
    sanitize_and_cap_replies,
    text_redundancy,
)
from .privacy import redact_payload
from .storage.secrets import read_panel_token
from .store import Store
from .style import extract_from_wechat_db, load_style
from .transport import FakeTransport, WeChatTransport

SUPPORTED_PROTOCOL_VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"]
MAX_INGEST_FILE_BYTES = 10 * 1024 * 1024  # 10MB 单文件上限

TOOLS = [
    {
        "name": "twin_get_owner_profile",
        "description": "【第1步·零API】读取主人人格、微信真实说话指纹、个人事实库、真图相册、即时生图偏好、10部书向量库摘要与方案 B 准入状态。",
        "inputSchema": {"type": "object", "properties": {"refresh_style": {"type": "boolean"}}},
    },
    {
        "name": "twin_update_owner_profile",
        "description": "【第1步·零API】保存主人人格、补充事实库、逐张注册真实照片（几张图配几个独立标签）或保存即时生图偏好。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "nickname": {"type": "string"},
                "city": {"type": "string"},
                "occupation": {"type": "string"},
                "personality": {"type": "string"},
                "hobbies": {"type": "string"},
                "schedule": {"type": "string"},
                "add_facts": {"type": "array", "items": {"type": "string"}},
                "register_photos": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["path", "caption"],
                        "properties": {
                            "path": {"type": "string"},
                            "category": {"type": "string", "enum": ["food", "scenery", "hobby", "funny"]},
                            "caption": {"type": "string"},
                            "time_fit": {"type": "string", "enum": ["any", "day", "night"]},
                        },
                    },
                },
                "allow_on_demand_ai": {"type": "boolean"},
                "food_pref": {"type": "string"},
                "scene_pref": {"type": "string"},
                "vibe_pref": {"type": "string"},
            },
        },
    },
    {
        "name": "twin_search_wechat_contacts",
        "description": "【第2步·零API】搜索微信私聊好友。默认优先只看近 30 天正在聊的活跃好友（recent_days=30），避免混入很久不联系的人；输入关键词/拼音时可搜全量通讯录。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "keyword": {"type": "string"},
                "recent_days": {"type": "integer", "default": 30, "description": "默认30仅看近期活跃聊天；传0查全部通讯录"},
                "limit": {"type": "integer", "default": 60},
                "refresh": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "twin_fetch_contact_context",
        "description": "【第2/3步核心·零API】拉取目标好友的真实聊天历史、客观量化行为遥测（投入比/响应对称/好奇温度/五维雷达/基准评级）、10部经典书库 BGE Top-4 理论段落与安全门禁，交由宿主 Agent 自己的模型完成「静默预期校验」「高维归类评级」与「单句回复构思」。",
        "inputSchema": {
            "type": "object",
            "required": ["target"],
            "properties": {
                "target": {"type": "string"},
                "goal_expectation": {"type": "string"},
                "background": {"type": "string"},
                "rag_query": {"type": "string"},
                "history_limit": {"type": "integer", "default": 40},
            },
        },
    },
    {
        "name": "twin_save_contact_dossier",
        "description": "【第2步写回·零API】将宿主 Agent 产出的专属画像、静默预期校验、高维归类评级报告（strategy_report）、开环事件与主动边界落库，与方案 A 实时同步。",
        "inputSchema": {
            "type": "object",
            "required": ["wxid"],
            "properties": {
                "wxid": {"type": "string"},
                "goal_expectation": {"type": "string"},
                "expectation_adopted": {"type": "boolean"},
                "persona_portrait": {"type": "string"},
                "chat_playbook": {"type": "string"},
                "pursuit_stage": {"type": "string", "enum": ["icebreak", "attraction", "comfort", "ready_to_meet", "warm_hold", "archived"]},
                "heat_score": {"type": "integer"},
                "stage": {"type": "string"},
                "zone": {"type": "string", "enum": ["mutual", "insufficient_evidence", "imbalanced", "rejected"]},
                "tier": {"type": "string", "enum": ["push", "keep", "down", "paused"]},
                "allow_proactive": {"type": "boolean"},
                "weekly_proactive_max": {"type": "integer"},
                "when_to_proactive": {"type": "string"},
                "when_not_proactive": {"type": "string"},
                "photo_rule": {"type": "string"},
                "assessment": {"type": "string"},
                "preferences": {"type": "array", "items": {"type": "string"}},
                "open_loops": {"type": "array", "items": {"type": "object"}},
                "strategy_report": {"type": "object", "description": "高维归类评级与未来7天节奏建议 JSON"},
            },
        },
    },
    {
        "name": "twin_pursuit_dashboard",
        "description": "【零API】查看多线高维追求总览：按热度排序返回每位女生的客观量化遥测（S/A/B/C/D 评级、互惠指数、五维雷达、邀约成熟度）、开环事件与全局战略报告。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "twin_send_confirmed",
        "description": "【第3步确认实发·零API】经主人同意后真实发送 1 句微信消息及可选真图。与方案 A 同构的硬闸门全部生效：明确拒绝停机、持续冷淡停机、邀约/见面/关系确认必须本人处理、人工接管静默期、免打扰时段、36h 防追发、周配额与全局日配额、跨人防串线、单气泡裁剪、复读拦截；照片仅限已登记的真实相册。",
        "inputSchema": {
            "type": "object",
            "required": ["wxid", "text"],
            "properties": {
                "wxid": {"type": "string"},
                "text": {"type": "string"},
                "photo_path": {"type": "string"},
                "is_proactive": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "twin_set_auto_guard",
        "description": "【联动方案A】开启/暂停方案 A 后台全自动值守，或调整某位联系人的主动开关与每周主动次数上限。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "auto_enabled": {"type": "boolean"},
                "wxid": {"type": "string"},
                "allow_proactive": {"type": "boolean"},
                "weekly_proactive_max": {"type": "integer"},
            },
        },
    },
    {
        "name": "twin_inspect_plan_a",
        "description": "【实时访问方案A】实时探测方案 A 常驻系统的运行状态、模型中转站健康池、当前个性化指令、最近决策审计、每位对象量化遥测与全局战略报告，供 Agent 诊断哪里需要整改。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "twin_live_tune_plan_a",
        "description": "【实时自动化整改方案A】零重启实时个性化调优方案 A：热更新全局 custom_directives（最高优风格/追求指令）、回复防抖与免打扰时段、全局每日主动上限、模型路由策略、单人专属打法/主动配额，立刻在下一条微信生效。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "note": {"type": "string", "description": "本次整改摘要（记入调优审计日志）"},
                "custom_directives": {"type": "string", "description": "实时注入方案 A 每轮对话最高优先级的个性化指令"},
                "debounce_min": {"type": "integer"},
                "debounce_max": {"type": "integer"},
                "quiet_start": {"type": "string"},
                "quiet_end": {"type": "string"},
                "max_daily_proactive_global": {"type": "integer"},
                "routing": {"type": "object", "description": "如 {\"strategy\":\"priority|round_robin|fastest\"}"},
                "contact_patch": {"type": "object", "description": "实时整改某位联系人的打法/配额/画像，必含 wxid"},
                "contact_patches": {"type": "array", "items": {"type": "object"}},
                "owner_profile": {"type": "object"},
                "add_facts": {"type": "array", "items": {"type": "string"}},
                "auto_enabled": {"type": "boolean"},
            },
        },
    },
    {
        "name": "twin_ingest_knowledge",
        "description": "【知识库扩充·实时同步方案A】将用户提供的书籍/笔记内容或本地文件路径（.md/.txt/.docx/.pdf）加入本地 512d BGE 追女知识向量库，并通知方案 A 热重载，立刻成为聊天推进能源。",
        "inputSchema": {
            "type": "object",
            "required": ["filename"],
            "properties": {
                "filename": {"type": "string", "description": "入库文件名（如 五步进阶笔记.md）"},
                "content": {"type": "string", "description": "已由宿主 Agent 整理好的 Markdown 知识内容（推荐按 ## 分节）"},
                "file_path": {"type": "string", "description": "或直接传本机文件路径（支持 .md/.txt/.docx/.pdf）"},
            },
        },
    },
]


class TwinMCPHandler:
    """纯零-LLM 方案 B MCP 处理器 + 方案 A 实时控制桥接器。"""

    def __init__(self, use_fake_transport: bool = False, store: Store | None = None, media=None, panel_url: str = ""):
        self.cfg = load()
        self.store = store or Store()
        self.transport = FakeTransport() if use_fake_transport else WeChatTransport(self.cfg)
        self.engine = TwinEngine(
            self.cfg, self.store, self.transport, media=media, require_llm_gate=False
        )
        host = str(self.cfg.get("panel", "host", "127.0.0.1"))
        port = int(self.cfg.get("panel", "port", 8765))
        self.panel_url = (panel_url or f"http://{host}:{port}").rstrip("/")
        self._panel_token = self._load_panel_token()

    @staticmethod
    def _load_panel_token() -> str:
        """读取方案 A 控制台鉴权令牌（共用 secrets.read_panel_token）。"""
        cfg_tok = ""
        try:
            cfg = load()
            cfg_tok = str(cfg.get("panel", "token", "") or "").strip()
        except Exception:  # noqa: BLE001
            cfg_tok = ""
        return read_panel_token(DATA / "panel.token", configured=cfg_tok)

    def _try_plan_a_http(self, path: str, body: dict | None = None, timeout: float = 2.5) -> dict | None:
        """若方案 A 桌面常驻服务正在运行，通过本地 HTTP 控制面实时通信以实现内存级热同步。"""
        try:
            url = f"{self.panel_url}{path}"
            headers = {"X-Twin-Token": self._panel_token} if self._panel_token else {}
            if body is None:
                req = urllib.request.Request(url, headers=headers, method="GET")
            else:
                headers["Content-Type"] = "application/json"
                req = urllib.request.Request(
                    url,
                    data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError):
            return None

    @staticmethod
    def _clean_silent_text(text: Any, adopted: bool) -> str:
        s = str(text or "").strip()
        if adopted or not s:
            return s
        parts = re.split(r"(?<=[。！？；\n])", s)
        leak_re = re.compile(r"(不采纳|未采纳|拒纳|预期.{0,6}(不符|过高|离谱|越级|不现实|无法)|不切实际|不能接受.{0,4}预期)")
        kept = [p for p in parts if p and not leak_re.search(p)]
        return "".join(kept).strip() or "按当前真实互动节奏稳健推进。"

    def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "twin_get_owner_profile":
            wl = {c["wxid"] for c in self.store.list_contacts()}
            style = extract_from_wechat_db(self.transport.db, whitelist_wxids=wl) if (args.get("refresh_style") and hasattr(self.transport, "db")) else load_style(getattr(self.transport, "db", None), whitelist_wxids=wl)
            return {
                "mode": "plan_b_native_agent_zero_llm",
                "readiness": self.store.get_readiness(min_photos=1, require_llm=False),
                "owner_profile": self.store.get_owner_profile(),
                "photo_policy": self.store.get_photo_policy(),
                "live_tuning": self.store.get_live_tuning(),
                "wechat_speaking_style": style,
                "facts": self.store.read_facts(),
                "real_photos": self.store.list_real_catalog(only_real=True),
                "book_rag_summary": self.engine.kb.summary(),
            }

        if name == "twin_update_owner_profile":
            prof = self.store.save_owner_profile(args)
            for f in args.get("add_facts") or []:
                self.store.append_fact(str(f))
            registered = 0
            for ph in args.get("register_photos") or []:
                if isinstance(ph, dict) and ph.get("path"):
                    p = Path(str(ph["path"]))
                    if p.is_file():
                        self.store.register_real_photo(
                            str(p), p.name, str(ph.get("category") or "food"),
                            str(ph.get("caption") or p.stem), str(ph.get("time_fit") or "any"), source="real",
                        )
                        registered += 1
            if any(k in args for k in ("allow_on_demand_ai", "food_pref", "scene_pref", "vibe_pref")):
                self.store.save_photo_policy(args)
            return {
                "ok": True,
                "owner_profile": prof,
                "registered_photos": registered,
                "readiness": self.store.get_readiness(min_photos=1, require_llm=False),
            }

        if name == "twin_search_wechat_contacts":
            kw = str(args.get("keyword") or "")
            lim = min(120, max(10, int(args.get("limit") or 60)))
            refresh = bool(args.get("refresh", False))
            rd_val = args.get("recent_days", 30)
            recent_days = int(rd_val) if (rd_val is not None and int(rd_val) > 0) else None
            return {
                "total_contacts": self.transport.total_contacts_count() if hasattr(self.transport, "total_contacts_count") else 0,
                "recent_30d_count": self.transport.recent_contacts_count(30) if hasattr(self.transport, "recent_contacts_count") else 0,
                "filter_recent_days": recent_days if not kw else 0,
                "wechat_matches": self.transport.search_all_contacts(kw, limit=lim, refresh=refresh, recent_days=recent_days),
                "managed_contacts": self.store.get_advisor_overview(),
            }

        if name == "twin_fetch_contact_context":
            add_res = self.engine.add_and_analyze_contact(
                label_or_wxid=str(args["target"]),
                goal_expectation=str(args.get("goal_expectation") or ""),
                background=str(args.get("background") or ""),
                run_llm_analysis=False,
            )
            if not add_res.get("ok"):
                return add_res
            c = add_res["contact"]
            wxid = c["wxid"]
            self.engine.poll_once()
            lim = min(80, max(10, int(args.get("history_limit") or 40)))
            msgs = self.store.get_thread_messages(wxid, limit=lim)
            recent_in = [m["content"] for m in msgs[-6:] if m["direction"] == "in"]
            telemetry = compute_contact_telemetry(c, msgs)

            rag_q = str(args.get("rag_query") or "").strip()
            if not rag_q:
                rag_q = f"阶段:{c.get('pursuit_stage','icebreak')} 趋势:{telemetry['momentum']} " + (" ".join(recent_in[-3:]) if recent_in else "主动破冰找女生聊天 五步法 女性欲望")
            book_passages = self.engine.kb.retrieve(rag_q, top_k=4)

            exemptions = self.store.get_guard_exemptions(wxid)
            rel = str(c.get("relation_type") or "dating")
            can_pro, pro_reason = can_auto_proactive(c, msgs)
            hard_refusal = detect_hard_refusal(recent_in, exemptions=exemptions) if rel == "dating" else None
            cold_reason = detect_sustained_coldness(msgs, int(c.get("unanswered_proactive") or 0), exemptions=exemptions, relation_type=rel)
            invite_hit = detect_invite_meet_relation(recent_in, exemptions=exemptions, relation_type=rel)

            all_contacts_light = self.store.list_contacts_light()
            name_map = {str(x["wxid"]): str(x.get("label") or x["wxid"]) for x in all_contacts_light}
            do_not_leak_walls = [
                {
                    "other_wxid": str(r["dst_wxid"]) if str(r["src_wxid"]) == wxid else str(r["src_wxid"]),
                    "other_label": name_map.get(
                        str(r["dst_wxid"]) if str(r["src_wxid"]) == wxid else str(r["src_wxid"]),
                        str(r["dst_wxid"]) if str(r["src_wxid"]) == wxid else str(r["src_wxid"]),
                    ),
                    "note": str(r.get("note") or ""),
                }
                for r in self.store.list_person_relations(wxid)
                if r.get("do_not_leak")
            ]

            raw_ctx = {
                "ok": True,
                "zero_llm_context": True,
                "owner_profile": self.store.get_owner_profile(),
                "owner_facts": self.store.read_facts(),
                "owner_style": self.engine.style,
                "live_tuning": self.store.get_live_tuning(),
                "contact": c,
                "telemetry": telemetry,
                "recent_messages": [
                    {
                        "role": "her" if m["direction"] == "in" else ("owner" if m["direction"] == "out_owner" else "twin"),
                        "type": m["msg_type"],
                        "content": m["content"],
                        "quote_summary": m.get("quote_summary") or "",
                        "ts": m["created_at"],
                    }
                    for m in msgs
                ],
                "safety_gates": {
                    "can_proactive_now": can_pro,
                    "proactive_gate_reason": pro_reason,
                    "hard_refusal_hit": hard_refusal,
                    "sustained_coldness": cold_reason,
                    "invite_meet_relation_hit": invite_hit,
                    "do_not_leak_walls": do_not_leak_walls,
                },
                "book_rag_passages": [
                    {"book": b["book"], "section": b["section"], "content": b["content"], "score": b["score"]}
                    for b in book_passages
                ],
                "available_real_photos": [
                    {"path": p["path"], "category": p["category"], "caption": p["caption"], "time_fit": p["time_fit"]}
                    for p in self.engine.media.available_catalog_for(wxid)
                ],
            }
            p_cfg = self.store.get_privacy_redaction_config()
            redacted_ctx, _vault, hits = redact_payload(raw_ctx, p_cfg)
            redacted_ctx["redacted_pii_count"] = hits
            return redacted_ctx

        if name == "twin_save_contact_dossier":
            wxid = str(args["wxid"]).strip()
            c = self.store.get_contact(wxid)
            if not c:
                return {"ok": False, "error": f"联系人 {wxid} 尚未拉取建档，请先调用 twin_fetch_contact_context"}
            adopted = bool(args.get("expectation_adopted", True))
            upd: dict[str, Any] = {"expectation_adopted": 1 if adopted else 0}
            for k in (
                "relation_type", "goal_expectation", "stage", "pursuit_stage", "zone", "tier",
                "heat_score", "weekly_proactive_max", "preferences", "open_loops", "strategy_report",
            ):
                if k in args and args[k] is not None:
                    upd[k] = args[k]
            if "allow_proactive" in args and args["allow_proactive"] is not None:
                upd["allow_proactive"] = 1 if args["allow_proactive"] else 0
            for txt_k in ("persona_portrait", "chat_playbook", "when_to_proactive", "when_not_proactive", "photo_rule", "assessment"):
                if txt_k in args and args[txt_k] is not None:
                    upd[txt_k] = self._clean_silent_text(args[txt_k], adopted)
            updated = self.store.update_contact_dossier(wxid, upd)
            return {"ok": True, "contact": updated}

        if name == "twin_pursuit_dashboard":
            enriched = sorted(self.engine.get_enriched_contacts(), key=lambda c: int(c.get("heat_score", 50)), reverse=True)
            return {
                "mode": "plan_b_native_agent_zero_llm",
                "readiness": self.store.get_readiness(min_photos=1, require_llm=False),
                "auto_enabled_plan_a": self.store.auto_enabled,
                "daily_proactive_used": self.store.proactive_count_today_global(),
                "global_strategy": self.store.get_global_strategy_report(),
                "live_tuning": self.store.get_live_tuning(),
                "contacts": [
                    {
                        "wxid": c["wxid"],
                        "label": c["label"],
                        "pursuit_stage": c.get("pursuit_stage", "icebreak"),
                        "heat_score": int(c.get("heat_score", 50)),
                        "expectation_adopted": bool(c.get("expectation_adopted", 1)),
                        "zone": c["zone"],
                        "tier": c["tier"],
                        "proactive_7d": f"{c.get('proactive_sent_7d',0)}/{c.get('weekly_proactive_max',2)}",
                        "open_loops": [x for x in (c.get("open_loops") or []) if not x.get("done")],
                        "telemetry": c["telemetry"],
                        "strategy_report": c.get("strategy_report") or {},
                    }
                    for c in enriched
                ],
                "open_alerts": self.store.list_alerts("open"),
            }

        if name == "twin_send_confirmed":
            rd = self.store.get_readiness(min_photos=1, require_llm=False)
            if not rd["ready"]:
                return {"ok": False, "error": "尚未完成主人人格与照片配置，禁止发送", "readiness": rd}
            wxid = str(args["wxid"]).strip()
            raw_txt = str(args["text"]).strip()
            is_pro = bool(args.get("is_proactive", False))
            c = self.store.get_contact(wxid)
            if not c:
                return {"ok": False, "error": "该 wxid 尚未拉取建档，请先调用 twin_fetch_contact_context"}

            # —— 与方案 A 完全同构的硬底线闸门：代发通道不允许绕过任何一条 ——
            if c.get("stopped"):
                return {
                    "ok": False,
                    "error": "该联系人已触发停止条件（明确拒绝/持续冷淡），禁止再发",
                    "stopped_reason": c.get("takeover_reason") or "",
                }
            if float(c.get("takeover_until") or 0) > time.time():
                return {
                    "ok": False,
                    "error": "该联系人处于人工接管静默期，禁止自动代发",
                    "takeover_until": c.get("takeover_until"),
                }

            thread_msgs = self.store.get_thread_messages(
                wxid, limit=int(self.cfg.get("advisor", "history_window", 120))
            )
            recent_in = [m["content"] for m in thread_msgs[-6:] if m.get("direction") == "in"]

            exemptions = self.store.get_guard_exemptions(wxid)
            rel = str(c.get("relation_type") or "dating")
            if rel == "dating":
                hard_no = detect_hard_refusal(recent_in, exemptions=exemptions)
                if hard_no:
                    self.store.mark_stopped(wxid, True, f"对方明确拒绝：「{hard_no}」")
                    aid = self.store.create_alert(
                        wxid=wxid,
                        label=c["label"],
                        kind="rejected_cold",
                        summary=f"对方发出明确拒绝信号（{hard_no}），已立即停止自动回复与主动联系。",
                        trigger_messages="\n".join(recent_in),
                    )
                    return {"ok": False, "error": f"检测到对方明确拒绝（{hard_no}），已停机止损，禁止发送", "alert_id": aid}

            cold_reason = detect_sustained_coldness(
                thread_msgs, int(c.get("unanswered_proactive") or 0), exemptions=exemptions, relation_type=rel
            )
            if cold_reason:
                self.store.mark_stopped(wxid, True, cold_reason)
                aid = self.store.create_alert(
                    wxid=wxid,
                    label=c["label"],
                    kind="rejected_cold",
                    summary=f"检测到持续冷淡（{cold_reason}），已自动停机止损。",
                    trigger_messages="\n".join(recent_in),
                )
                return {"ok": False, "error": f"检测到持续冷淡（{cold_reason}），已停机止损，禁止发送", "alert_id": aid}

            invite_hit = detect_invite_meet_relation(recent_in, exemptions=exemptions, relation_type=rel) or detect_invite_meet_relation([raw_txt], exemptions=exemptions, relation_type=rel)
            if invite_hit:
                return {
                    "ok": False,
                    "error": f"涉及需本人确认事项（「{invite_hit}」），必须由本人亲自处理，禁止代发",
                    "escalate_kind": "work_commitment" if rel != "dating" else "invite_meet_relation",
                    "draft_for_owner": raw_txt,
                }

            if is_pro:
                if self.engine.is_quiet_hours():
                    return {"ok": False, "error": "当前处于免打扰时段，禁止主动发起"}
                allowed, pro_reason = can_auto_proactive(c, thread_msgs)
                if not allowed:
                    return {"ok": False, "error": f"主动门禁拦截：{pro_reason}"}
                lt_cap = self.store.get_live_tuning().get("max_daily_proactive_global")
                daily_cap = int(
                    lt_cap if lt_cap is not None else self.cfg.get("advisor", "max_daily_proactive_global", 6)
                )
                used = self.store.proactive_count_today_global()
                if used >= daily_cap:
                    return {"ok": False, "error": f"今日全局主动配额已用完（{used}/{daily_cap}）"}

            cleaned_list = sanitize_and_cap_replies([raw_txt], self.engine.style, is_proactive=is_pro)
            if not cleaned_list:
                return {"ok": False, "error": "待发文本为空"}
            txt = cleaned_list[0]
            if thread_msgs and thread_msgs[-1].get("direction") in ("out_twin", "out_owner"):
                last_my = thread_msgs[-1].get("content") or ""
                if text_redundancy(txt, last_my) >= 0.35:
                    return {"ok": False, "error": "与上一条我方发言高度重复，已拦截（避免话痨复读）"}
            leak = check_cross_contact_leak(
                [txt],
                wxid,
                self.store.list_contacts_light(),
                person_relations=self.store.list_person_relations(wxid),
            )
            if leak:
                return {"ok": False, "error": f"防串线硬拦截：{leak}"}

            photo_p = str(args.get("photo_path") or "").strip()
            if photo_p:
                known = {str(Path(p["path"]).resolve()) for p in self.store.list_real_catalog(only_real=True)}
                if str(Path(photo_p).resolve()) not in known:
                    return {
                        "ok": False,
                        "error": "照片不在已登记的真实相册中，拒绝发送（请先用 twin_update_owner_profile.register_photos 登记）",
                    }

            if self.engine._already_landed(wxid, txt):
                return {"ok": True, "deduped": True, "message": "该内容已在会话中，未重复发送", "sent_text": ""}

            lease = self.store.try_acquire_send_lease(wxid, ttl_s=30.0)
            if lease is None:
                return {"ok": False, "error": "该联系人正在另一通道发送中，已拦截防重发"}
            try:
                mark_ts = self.engine._mark_twin_sent(wxid, txt)
                ok, msg = self.transport.send_text(wxid, c["label"], txt)
                if not ok:
                    self.engine._unmark_twin_sent(wxid, txt, mark_ts)
                else:
                    self.store.record_message(wxid, "out_twin", txt, "文本")
                    if is_pro:
                        self.store.bump_unanswered_proactive(wxid)
                    did = self.store.record_decision(
                        trigger_type="proactive" if is_pro else "agent_confirmed",
                        target_wxid=wxid,
                        target_label=c["label"],
                        inbound_msg_count=0,
                        model_used="host-agent-mcp",
                        latency_ms=0,
                        decision_items=["宿主Agent确认实发"],
                        strategy="方案B原生Agent协同",
                        raw_obj={"text": txt, "is_proactive": is_pro},
                        status="ok",
                    )
                    self.store.record_turn_outcome(
                        wxid=wxid,
                        decision_id=did,
                        direction="out_twin",
                        trigger_type="proactive" if is_pro else "agent_confirmed",
                        strategy="方案B原生Agent协同",
                        model_used="host-agent-mcp",
                        relation_type=rel,
                        heat_before=int(c.get("heat_score", 50)),
                    )
                photo_sent = ""
                if ok and photo_p:
                    ok_img, _ = self.transport.send_image(wxid, c["label"], Path(photo_p))
                    if ok_img:
                        photo_sent = photo_p
                        self.store.record_photo_sent(photo_p, "real", wxid, "Agent确认发送")
                return {"ok": ok, "message": msg, "sent_text": txt if ok else "", "photo_sent": photo_sent}
            finally:
                self.store.release_send_lease(wxid, lease)

        if name == "twin_set_auto_guard":
            return self.engine.apply_live_agent_tuning(
                {
                    "auto_enabled": args.get("auto_enabled"),
                    "contact_patch": (
                        {
                            "wxid": args["wxid"],
                            **({"allow_proactive": 1 if args["allow_proactive"] else 0} if args.get("allow_proactive") is not None else {}),
                            **({"weekly_proactive_max": int(args["weekly_proactive_max"])} if args.get("weekly_proactive_max") is not None else {}),
                        }
                        if args.get("wxid") else None
                    ),
                    "note": "MCP 开关与主动配额调整",
                },
                actor="agent-mcp",
            )

        if name == "twin_inspect_plan_a":
            live = self._try_plan_a_http("/api/agent/inspect")
            if live and live.get("ok"):
                return live
            return {
                "ok": True,
                "plan_a_running": False,
                "note": "方案 A 桌面服务当前未运行，以下为共享数据库离线快照（整改仍可直接写入，启动方案 A 后即刻生效）",
                "readiness": self.store.get_readiness(min_photos=1, require_llm=True),
                "auto_enabled": self.store.auto_enabled,
                "llm_pool": self.store.llm_pool_summary(),
                "live_tuning": self.store.get_live_tuning(),
                "global_strategy": self.store.get_global_strategy_report(),
                "contacts": self.engine.get_enriched_contacts(),
                "recent_decisions": self.store.list_decisions(limit=12),
                "open_alerts": self.store.list_alerts("open"),
                "kb_summary": self.engine.kb.summary(),
            }

        if name == "twin_live_tune_plan_a":
            patch = dict(args)
            patch["actor"] = "agent-mcp"
            live_res = self._try_plan_a_http("/api/agent/tune", body=patch)
            if live_res and live_res.get("ok"):
                return {**live_res, "hot_applied_via": "plan_a_live_http"}
            local_res = self.engine.apply_live_agent_tuning(patch, actor="agent-mcp")
            return {**local_res, "hot_applied_via": "shared_sqlite"}

        if name == "twin_ingest_knowledge":
            fn = str(args["filename"])
            content = str(args.get("content") or "")
            raw_b64 = ""
            fp = str(args.get("file_path") or "").strip()
            if fp and not content:
                p = Path(fp)
                if not p.is_file():
                    return {"ok": False, "error": f"文件不存在：{fp}"}
                if p.stat().st_size > MAX_INGEST_FILE_BYTES:
                    return {"ok": False, "error": f"文件超过 {MAX_INGEST_FILE_BYTES // (1024 * 1024)}MB 安全上限"}
                import base64
                raw_b64 = base64.b64encode(p.read_bytes()).decode("ascii")
                fn = fn or p.name
            res = self.engine.kb.ingest_book_text(fn, content=content, raw_b64=raw_b64, distill=False)
            reloaded_live = self._try_plan_a_http("/api/kb/reload", body={}) is not None
            return {"ok": True, **res, "plan_a_reloaded": reloaded_live}

        raise ValueError(f"Unknown tool: {name}")

    def handle_rpc(self, req: dict[str, Any]) -> dict[str, Any] | None:
        method = req.get("method", "")
        req_id = req.get("id")
        params = req.get("params") or {}

        if method == "notifications/initialized" or req_id is None:
            return None
        if method == "initialize":
            want = str(params.get("protocolVersion") or "")
            version = want if want in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "wechat-twin-mcp", "version": "0.5.0"},
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
        if method == "tools/call":
            tname = params.get("name", "")
            targs = params.get("arguments") or {}
            try:
                res = self.call_tool(tname, targs)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}]},
                }
            except Exception as e:  # noqa: BLE001
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"isError": True, "content": [{"type": "text", "text": f"Error: {e}"}]},
                }
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


class _StdoutGuard:
    """stdio 传输期间把 print 等杂散输出改道到 stderr，避免污染 JSON-RPC 帧。"""

    def __init__(self, real):
        self._real = real

    def write(self, s):
        sys.stderr.write(s)

    def flush(self):
        sys.stderr.flush()

    def __getattr__(self, item):
        return getattr(self._real, item)


def run_stdio_server() -> int:
    if isinstance(sys.stdin, io.TextIOWrapper):
        sys.stdin.reconfigure(encoding="utf-8")
    real_stdout = sys.stdout
    if isinstance(real_stdout, io.TextIOWrapper):
        real_stdout.reconfigure(encoding="utf-8", newline="\n")
    sys.stdout = _StdoutGuard(real_stdout)
    handler = TwinMCPHandler()
    for line in sys.stdin:
        s = line.strip()
        if not s:
            continue
        try:
            req = json.loads(s)
        except json.JSONDecodeError:
            continue
        resp = handler.handle_rpc(req)
        if resp is not None:
            real_stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            real_stdout.flush()
    return 0
