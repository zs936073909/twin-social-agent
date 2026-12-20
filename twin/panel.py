"""Twin 本地 HTTP 后端服务（直出 twin/static/index.html + 本地静态库 Tailwind/daisyUI/Alpine/bigger-picture + 全套 JSON API）。"""
from __future__ import annotations

import hmac
import json
import logging
import mimetypes
import os
import secrets
import subprocess
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .config import DATA
from .llm import PROVIDER_PRESETS, fetch_remote_models, normalize_base_url
from .style import extract_from_wechat_db, load_style

log = logging.getLogger("twin.panel")
STATIC_DIR = Path(__file__).resolve().parent / "static"
TOKEN_FILE = DATA / "panel.token"


class PanelServer:
    def __init__(self, engine, on_shutdown=None):
        self.engine = engine
        self.host = str(engine.cfg.get("panel", "host", "127.0.0.1"))
        self.port = int(engine.cfg.get("panel", "port", 8765))
        self._on_shutdown = on_shutdown
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._closing_deadline: float = 0.0
        self.token = self._load_or_create_token()

    def _load_or_create_token(self) -> str:
        """控制台鉴权令牌：优先 config.toml，其次本地持久化文件，都没有则新建。"""
        cfg_token = str(self.engine.cfg.get("panel", "token", "") or "").strip()
        if cfg_token:
            return cfg_token
        try:
            if TOKEN_FILE.is_file():
                saved = TOKEN_FILE.read_text(encoding="utf-8").strip()
                if saved:
                    return saved
        except Exception:
            pass
        token = secrets.token_urlsafe(32)
        try:
            TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
            TOKEN_FILE.write_text(token, encoding="utf-8")
            os.chmod(TOKEN_FILE, 0o600)
        except Exception as e:
            log.warning("无法持久化控制台令牌，本次运行使用内存令牌：%s", e)
        return token

    def _trigger_shutdown(self, reason: str) -> None:
        log.info("收到退出指令 (%s)，正在安全关闭...", reason)
        if self._on_shutdown:
            threading.Thread(target=self._on_shutdown, daemon=True).start()
        else:
            self.engine.stop()
            os._exit(0)

    def start(self, open_app_window: bool = False) -> str:
        eng = self.engine
        panel_self = self
        root_dir = str(Path(__file__).resolve().parent.parent)
        py_exe = str(Path(root_dir) / ".venv" / "Scripts" / "python.exe")

        def _window_close_watchdog():
            while True:
                time.sleep(1.0)
                dl = panel_self._closing_deadline
                if dl > 0 and time.time() >= dl and eng.store.exit_on_window_close:
                    panel_self._trigger_shutdown("控制台窗口已关闭且开启了关窗即退出")
                    return

        threading.Thread(target=_window_close_watchdog, name="ui-close-watchdog", daemon=True).start()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _host_ok(self) -> bool:
                """只接受本机 Host，挡住 DNS rebinding。"""
                host = (self.headers.get("Host") or "").split(":")[0].strip().lower()
                return host in ("127.0.0.1", "localhost", "[::1]")

            def _origin_ok(self, strict: bool) -> bool:
                origin = self.headers.get("Origin")
                if origin is None:
                    return not strict
                o = urlparse(origin)
                if o.hostname not in ("127.0.0.1", "localhost", "[::1]"):
                    return False
                return o.port in (None, panel_self.port)

            def _token_ok(self) -> bool:
                supplied = self.headers.get("X-Twin-Token") or ""
                if not supplied:
                    supplied = (parse_qs(urlparse(self.path).query).get("token") or [""])[0]
                return bool(supplied) and hmac.compare_digest(supplied, panel_self.token)

            def _send_json(self, obj: dict, code: int = 200):
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _send_file(self, path: Path, cache: str = "no-cache"):
                if not path.is_file():
                    self.send_error(404)
                    return
                data = path.read_bytes()
                ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
                if ctype.startswith("text/") or ctype.endswith("javascript") or ctype.endswith("json"):
                    ctype += "; charset=utf-8"
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", cache)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                parsed = urlparse(self.path)
                if not self._host_ok():
                    self.send_error(403)
                    return

                if parsed.path == "/api/bootstrap":
                    return self._send_json({"token": panel_self.token})

                if parsed.path.startswith("/api/") and not self._token_ok():
                    self.send_error(401)
                    return

                if parsed.path == "/":
                    eng.ui_ever_connected = True
                    eng.last_ui_heartbeat = time.time()
                    panel_self._closing_deadline = 0.0
                    self._send_file(STATIC_DIR / "index.html", cache="no-cache")
                    return

                if parsed.path.startswith("/static/"):
                    rel = parsed.path[len("/static/"):]
                    target = (STATIC_DIR / rel).resolve()
                    try:
                        target.relative_to(STATIC_DIR.resolve())
                    except ValueError:
                        self.send_error(403)
                        return
                    self._send_file(target, cache="public, max-age=86400")
                    return

                if parsed.path == "/api/photo/raw":
                    qs = parse_qs(parsed.query)
                    req_p = Path((qs.get("path") or [""])[0]).resolve()
                    allowed_paths = {Path(x["path"]).resolve() for x in eng.store.list_real_catalog()}
                    if req_p not in allowed_paths or not req_p.is_file():
                        self.send_error(404)
                        return
                    self._send_file(req_p, cache="max-age=3600")
                    return

                if parsed.path == "/api/state":
                    eng.ui_ever_connected = True
                    eng.last_ui_heartbeat = time.time()
                    panel_self._closing_deadline = 0.0
                    qs = parse_qs(parsed.query)
                    contacts = eng.get_enriched_contacts()
                    wxid = (qs.get("wxid") or [""])[0] or (contacts[0]["wxid"] if contacts else "")
                    now = time.time()
                    pend_view = {}
                    with eng._lock:
                        for k, pb in eng.pending.items():
                            pend_view[k] = {"count": len(pb.messages), "due_in": pb.due_at - now}
                    _, readiness = eng.check_ready_to_chat()
                    self._send_json({
                        "now": now,
                        "self_nickname": getattr(eng.transport, "self_nickname", ""),
                        "readiness": readiness,
                        "mode": eng.store.mode,
                        "drafts": eng.drafts_view(),
                        "auto_enabled": eng.store.auto_enabled and readiness["ready"],
                        "exit_on_window_close": eng.store.exit_on_window_close,
                        "photo_gen_status": eng.photo_gen_status,
                        "inflight": eng.inflight_list(),
                        "metrics": eng.store.get_metrics(),
                        "alerts": eng.store.list_alerts("open"),
                        "contacts": contacts,
                        "global_strategy": eng.store.get_global_strategy_report(),
                        "live_tuning": eng.store.get_live_tuning(),
                        "pending": pend_view,
                        "thread": eng.store.get_thread_messages(wxid, limit=50) if wxid else [],
                        "decisions": eng.store.list_decisions(limit=20),
                        "owner_profile": eng.store.get_owner_profile(),
                        "photo_policy": eng.store.get_photo_policy(),
                        "style": eng.style,
                        "facts": eng.store.read_facts(),
                        "real_catalog": eng.store.list_real_catalog(),
                        "kb_summary": eng.kb.summary(),
                        "kb_backend": eng.kb.backend,
                        "llm_providers": eng.store.list_llm_providers(mask_key=True),
                        "llm_pool": eng.store.llm_pool_summary(),
                        "llm_usage_today": eng.store.llm_usage_summary(days=1),
                        "llm_usage_7d": eng.store.llm_usage_summary(days=7),
                        "llm_presets": PROVIDER_PRESETS,
                        "root_dir": root_dir,
                        "python_exe": py_exe,
                    })
                    return

                if parsed.path == "/api/agent/inspect":
                    _, readiness = eng.check_ready_to_chat()
                    return self._send_json({
                        "ok": True,
                        "plan_a_running": True,
                        "readiness": readiness,
                        "auto_enabled": eng.store.auto_enabled,
                        "llm_pool": eng.store.llm_pool_summary(),
                        "live_tuning": eng.store.get_live_tuning(),
                        "global_strategy": eng.store.get_global_strategy_report(),
                        "owner_profile": eng.store.get_owner_profile(),
                        "contacts": eng.get_enriched_contacts(),
                        "recent_decisions": eng.store.list_decisions(limit=12),
                        "open_alerts": eng.store.list_alerts("open"),
                        "kb_summary": eng.kb.summary(),
                        "metrics": eng.store.get_metrics(),
                    })

                if parsed.path == "/api/wx_contacts":
                    qs = parse_qs(parsed.query)
                    kw = (qs.get("q") or [""])[0]
                    refresh = (qs.get("refresh") or ["0"])[0] == "1"
                    lim = min(150, max(20, int((qs.get("limit") or ["100"])[0])))
                    rd_raw = (qs.get("recent_days") or [""])[0].strip()
                    recent_days = int(rd_raw) if rd_raw.isdigit() else None
                    managed_ids = {c["wxid"] for c in eng.store.list_contacts()}
                    items = eng.transport.search_all_contacts(kw, limit=lim, refresh=refresh, recent_days=recent_days)
                    for it in items:
                        it["already_added"] = it["wxid"] in managed_ids
                    total = eng.transport.total_contacts_count() if hasattr(eng.transport, "total_contacts_count") else len(items)
                    rec_30 = eng.transport.recent_contacts_count(30) if hasattr(eng.transport, "recent_contacts_count") else len(items)
                    rec_7 = eng.transport.recent_contacts_count(7) if hasattr(eng.transport, "recent_contacts_count") else len(items)
                    return self._send_json({
                        "items": items,
                        "total_contacts": total,
                        "recent_30d_count": rec_30,
                        "recent_7d_count": rec_7,
                    })

                self.send_error(404)

            def do_POST(self):
                p = urlparse(self.path).path
                if not self._host_ok():
                    self.send_error(403)
                    return

                if p == "/api/window_closing":
                    # 关窗信标走 sendBeacon，带不了自定义头；改为强制同源校验
                    if not self._origin_ok(strict=True):
                        self.send_error(403)
                        return
                else:
                    if not self._token_ok():
                        self.send_error(401)
                        return
                    ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                    if ctype != "application/json" or not self._origin_ok(strict=False):
                        self.send_error(403)
                        return

                ln = int(self.headers.get("Content-Length") or 0)
                if ln > 8 * 1024 * 1024:
                    self.send_error(413)
                    return
                body = json.loads(self.rfile.read(ln).decode("utf-8") or "{}") if ln else {}

                if p == "/api/window_closing":
                    if eng.store.exit_on_window_close:
                        panel_self._closing_deadline = time.time() + 5.0
                    return self._send_json({"ok": True})

                if p == "/api/shutdown":
                    self._send_json({"ok": True})
                    panel_self._trigger_shutdown("用户点击退出程序")
                    return

                if p == "/api/master_switch":
                    want_on = bool(body.get("enabled"))
                    if want_on:
                        ready, rd = eng.check_ready_to_chat()
                        if not ready:
                            return self._send_json({
                                "ok": False,
                                "error": "尚未完成建档：" + "；".join(rd["missing"]),
                                "readiness": rd,
                            })
                    eng.store.set_kv("auto_enabled", "1" if want_on else "0")
                    return self._send_json({"ok": True, "auto_enabled": eng.store.auto_enabled, "mode": eng.store.mode})

                if p == "/api/exit_policy":
                    eng.store.set_kv("exit_on_window_close", "1" if body.get("exit_on_close") else "0")
                    panel_self._closing_deadline = 0.0
                    return self._send_json({"ok": True})

                if p == "/api/owner":
                    prof = eng.store.save_owner_profile(body)
                    return self._send_json({"ok": True, "owner_profile": prof, "readiness": eng.check_ready_to_chat()[1]})

                if p == "/api/owner/rescan_style":
                    eng.style = extract_from_wechat_db(eng.transport.db) if hasattr(eng.transport, "db") else load_style()
                    return self._send_json({"ok": True, "style": eng.style})

                if p == "/api/photo/policy":
                    pol = eng.store.save_photo_policy(body)
                    return self._send_json({"ok": True, "photo_policy": pol, "readiness": eng.check_ready_to_chat()[1]})

                if p == "/api/photo/upload":
                    # 支持单张或逐张独立标签批量提交（1张1标签，N张N标签）
                    items = body.get("items")
                    if isinstance(items, list):
                        saved_list = []
                        for it in items:
                            saved_list.append(eng.media.save_uploaded_photo(
                                filename=str(it["filename"]),
                                b64_data=str(it["b64"]),
                                category=str(it.get("category") or "food"),
                                caption=str(it.get("caption") or ""),
                                time_fit=str(it.get("time_fit") or "any"),
                            ))
                        return self._send_json({"ok": True, "count": len(saved_list), "items": saved_list})
                    saved = eng.media.save_uploaded_photo(
                        filename=str(body["filename"]),
                        b64_data=str(body["b64"]),
                        category=str(body.get("category") or "food"),
                        caption=str(body.get("caption") or ""),
                        time_fit=str(body.get("time_fit") or "any"),
                    )
                    return self._send_json({"ok": True, **saved})

                if p == "/api/photo/ai_backfill":
                    if eng.photo_gen_status.get("running"):
                        return self._send_json({"ok": False, "error": "已有 AI 生图任务在运行，请稍候"})
                    cnt = max(1, min(6, int(body.get("count") or 2)))
                    food_p = str(body.get("food_pref") or "")
                    scene_p = str(body.get("scene_pref") or "")
                    vibe_p = str(body.get("vibe_pref") or "")

                    def _bg_gen():
                        def _upd(st_dict):
                            eng.photo_gen_status = st_dict

                        try:
                            eng.media.plan_and_backfill_photos(
                                eng.llm, eng.store.get_owner_profile(), cnt, food_p, scene_p, vibe_p, on_progress=_upd
                            )
                        except Exception as e:
                            eng.photo_gen_status = {"running": False, "step": f"生图异常: {e}", "done": 0, "total": cnt}

                    threading.Thread(target=_bg_gen, name="ai-photo-backfill", daemon=True).start()
                    return self._send_json({"ok": True})

                if p == "/api/photo/regen":
                    if eng.photo_gen_status.get("running"):
                        return self._send_json({"ok": False, "error": "已有生图任务进行中"})
                    old_path = str(body.get("path") or "")
                    cat = str(body.get("category") or "food")
                    cap = str(body.get("caption") or "日常美食实拍")

                    def _bg_one():
                        eng.photo_gen_status = {"running": True, "step": f"正在重新生成「{cap}」...", "done": 0, "total": 1}
                        try:
                            created = eng.media.plan_and_backfill_photos(
                                eng.llm, eng.store.get_owner_profile(), 1,
                                cap if cat == "food" else "", cap if cat == "scenery" else "",
                                "手机第一视角自然光真实感",
                            )
                            if created and old_path:
                                try:
                                    eng.store.delete_real_photo(old_path)
                                except ValueError:
                                    pass
                            eng.photo_gen_status = {"running": False, "step": f"已重绘「{cap}」" if created else "重绘失败，请重试", "done": len(created), "total": 1}
                        except Exception as e:
                            eng.photo_gen_status = {"running": False, "step": f"重绘异常: {e}", "done": 0, "total": 1}

                    threading.Thread(target=_bg_one, name="ai-photo-regen", daemon=True).start()
                    return self._send_json({"ok": True})

                if p == "/api/photo/delete":
                    try:
                        eng.store.delete_real_photo(str(body["path"]))
                    except ValueError as e:
                        return self._send_json({"ok": False, "error": str(e)}, 403)
                    return self._send_json({"ok": True})

                if p == "/api/contact/add":
                    res = eng.add_and_analyze_contact(
                        label_or_wxid=str(body.get("target") or ""),
                        goal_expectation=str(body.get("goal_expectation") or ""),
                        background=str(body.get("background") or ""),
                        run_llm_analysis=True,
                    )
                    return self._send_json(res)

                if p == "/api/contact/update":
                    c = eng.store.update_contact_dossier(str(body["wxid"]), body)
                    return self._send_json({"ok": True, "contact": c})

                if p == "/api/contact/remove":
                    wxid = str(body["wxid"])
                    with eng._lock:
                        eng.pending.pop(wxid, None)
                    eng.store.remove_contact(wxid)
                    return self._send_json({"ok": True})

                if p == "/api/chat/rehearse":
                    wxid = str(body.get("wxid") or "")
                    sim_msg = str(body.get("message") or "").strip()
                    if not wxid or not sim_msg:
                        return self._send_json({"ok": False, "error": "请选择联系人并输入模拟消息"})
                    res = eng.process_contact_turn(
                        wxid=wxid,
                        trigger_type="agent_propose",
                        batch_messages=[{"msg_type": "文本", "content": sim_msg}],
                        dry_run=True,
                    )
                    return self._send_json({"ok": True, **res})

                if p == "/api/fact":
                    eng.store.append_fact(str(body.get("fact") or ""))
                    return self._send_json({"ok": True})

                if p == "/api/fact/delete":
                    eng.store.delete_fact(str(body.get("fact") or ""))
                    return self._send_json({"ok": True})

                if p == "/api/kb/search":
                    return self._send_json({"hits": eng.kb.retrieve(str(body.get("query") or ""), top_k=4)})

                if p == "/api/kb/upload_book":
                    fn = str(body.get("filename") or "custom_book.md")
                    content = str(body.get("content") or "")
                    raw_b64 = str(body.get("b64") or "")
                    distill = bool(body.get("distill", False))
                    try:
                        res = eng.kb.ingest_book_text(
                            fn,
                            content=content,
                            raw_b64=raw_b64,
                            llm=eng.llm if distill else None,
                            distill=distill,
                        )
                        return self._send_json({"ok": True, **res})
                    except Exception as e:
                        return self._send_json({"ok": False, "error": str(e)})

                if p == "/api/kb/delete_book":
                    try:
                        return self._send_json(eng.kb.delete_book(str(body.get("file") or "")))
                    except Exception as e:
                        return self._send_json({"ok": False, "error": str(e)})

                if p == "/api/kb/reload":
                    eng.kb.reload()
                    return self._send_json({"ok": True, "kb_summary": eng.kb.summary()})

                # ---------------- 高维单人诊断 / 全局战略沙盘 / Agent 实时热整改 ----------------
                if p == "/api/analysis/contact":
                    try:
                        return self._send_json(eng.analyze_contact_high_dim(str(body["wxid"])))
                    except Exception as e:
                        return self._send_json({"ok": False, "error": str(e)})

                if p == "/api/analysis/global":
                    try:
                        return self._send_json(eng.analyze_global_portfolio())
                    except Exception as e:
                        return self._send_json({"ok": False, "error": str(e)})

                if p == "/api/agent/tune":
                    actor = str(body.get("actor") or "agent")
                    return self._send_json(eng.apply_live_agent_tuning(body, actor=actor))

                if p == "/api/alert/fact":
                    return self._send_json(eng.answer_missing_fact_and_resume(int(body["alert_id"]), str(body["answer"])))

                if p == "/api/alert/send":
                    aid = int(body["alert_id"])
                    txt = str(body.get("text") or "").strip()
                    al = eng.store.get_alert(aid)
                    if not al or not txt:
                        return self._send_json({"ok": False}, 400)
                    res = eng.confirm_send_text(al["wxid"], txt)
                    if res.get("ok"):
                        eng.store.resolve_alert(aid, f"本人确认发送：{txt}", mark_intervened=True)
                    return self._send_json(res)

                if p == "/api/alert/dismiss":
                    eng.store.resolve_alert(int(body["alert_id"]), "本人已知悉并自行处理", mark_intervened=True)
                    return self._send_json({"ok": True})

                if p == "/api/draft/generate":
                    return self._send_json(eng.generate_draft(str(body["wxid"]), str(body.get("kind") or "reply")))

                if p == "/api/draft/send":
                    wxid = str(body["wxid"])
                    txt = str(body.get("text") or "").strip()
                    return self._send_json(eng.confirm_send_text(wxid, txt))

                if p == "/api/draft/dismiss":
                    return self._send_json(eng.dismiss_draft(str(body["wxid"])))

                if p == "/api/contact/backfill_facts":
                    return self._send_json(eng.backfill_contact_facts(str(body["wxid"])))

                if p == "/api/takeover":
                    wxid = str(body["wxid"])
                    if body.get("takeover"):
                        eng.store.set_takeover(wxid, 24.0, "你在控制台点击了「我来接管」")
                    else:
                        eng.store.mark_stopped(wxid, False)
                        eng.store.set_takeover(wxid, 0.0, "")
                    return self._send_json({"ok": True})

                if p == "/api/flush":
                    wxid = str(body["wxid"])
                    if eng.store.mode == "confirm":
                        # 确认模式：点一下只生成草稿，绝不发送
                        return self._send_json(eng.generate_draft(wxid, "reply"))
                    with eng._lock:
                        pb = eng.pending.pop(wxid, None)
                    if pb:
                        return self._send_json(eng.process_contact_turn(wxid, "inbound_batch", pb.messages))
                    return self._send_json({"status": "nothing_pending"})

                if p == "/api/proactive":
                    wxid = str(body["wxid"])
                    if eng.store.mode == "confirm":
                        return self._send_json(eng.generate_draft(wxid, "proactive"))
                    return self._send_json(eng.process_contact_turn(wxid, "proactive", []))

                if p == "/api/review":
                    return self._send_json(eng.run_daily_review())

                # ---------------- 多供应商 / 中转站渠道与真连通探活 API ----------------
                if p == "/api/providers/save":
                    data = dict(body)
                    if data.get("base_url"):
                        data["base_url"] = normalize_base_url(str(data["base_url"]))
                    if not data.get("base_url") or not str(data.get("model") or "").strip():
                        return self._send_json({"ok": False, "error": "Base URL 和模型 ID 不能为空"})
                    saved = eng.store.save_llm_provider(data)
                    probe_res = None
                    if body.get("auto_probe", True) and saved.get("enabled"):
                        probe_res = eng.llm.probe_provider(saved, persist=True)
                    masked = [x for x in eng.store.list_llm_providers(mask_key=True) if x["id"] == saved["id"]]
                    return self._send_json({
                        "ok": True,
                        "provider": masked[0] if masked else None,
                        "probe": probe_res,
                        "llm_pool": eng.store.llm_pool_summary(),
                        "readiness": eng.check_ready_to_chat()[1],
                    })

                if p == "/api/providers/batch_save":
                    base_url = normalize_base_url(str(body.get("base_url") or ""))
                    models = [str(m).strip() for m in (body.get("models") or []) if str(m).strip()]
                    if not base_url or not models:
                        return self._send_json({"ok": False, "error": "Base URL 不能为空且请至少勾选 1 个模型"})
                    base_data = dict(body)
                    base_data["base_url"] = base_url
                    saved_list = eng.store.batch_save_llm_providers(base_data, models)
                    probe_results = []
                    if body.get("auto_probe", True) and saved_list:
                        probe_results = eng.llm.probe_ids([x["id"] for x in saved_list])
                    return self._send_json({
                        "ok": True,
                        "count": len(saved_list),
                        "probe_results": probe_results,
                        "llm_pool": eng.store.llm_pool_summary(),
                        "readiness": eng.check_ready_to_chat()[1],
                    })

                if p == "/api/providers/delete":
                    eng.store.delete_llm_provider(int(body["id"]))
                    return self._send_json({
                        "ok": True,
                        "llm_pool": eng.store.llm_pool_summary(),
                        "readiness": eng.check_ready_to_chat()[1],
                    })

                if p == "/api/providers/toggle":
                    pid = int(body["id"])
                    cur = eng.store.get_llm_provider(pid)
                    if not cur:
                        return self._send_json({"ok": False, "error": "渠道不存在"})
                    cur["enabled"] = bool(body.get("enabled"))
                    saved = eng.store.save_llm_provider(cur)
                    probe_res = None
                    if saved["enabled"] and saved.get("status") == "untested":
                        probe_res = eng.llm.probe_provider(saved, persist=True)
                    return self._send_json({
                        "ok": True,
                        "probe": probe_res,
                        "llm_pool": eng.store.llm_pool_summary(),
                        "readiness": eng.check_ready_to_chat()[1],
                    })

                if p == "/api/providers/reorder":
                    ids = [int(x) for x in (body.get("ids") or [])]
                    eng.store.reorder_llm_providers(ids)
                    return self._send_json({"ok": True})

                if p == "/api/providers/routing":
                    rc = eng.store.save_llm_routing_config(body)
                    return self._send_json({"ok": True, "routing": rc})

                if p == "/api/providers/fetch_models":
                    base_url = str(body.get("base_url") or "")
                    api_key = str(body.get("api_key") or "")
                    if body.get("id") and (not api_key or "****" in api_key):
                        cur = eng.store.get_llm_provider(int(body["id"]))
                        if cur:
                            api_key = str(cur.get("api_key") or "")
                            base_url = base_url or str(cur.get("base_url") or "")
                    return self._send_json(fetch_remote_models(base_url, api_key))

                if p == "/api/providers/probe":
                    if body.get("id") and not body.get("draft_override"):
                        cur = eng.store.get_llm_provider(int(body["id"]))
                        if not cur:
                            return self._send_json({"ok": False, "error": "渠道不存在"})
                        res = eng.llm.probe_provider(cur, persist=True)
                    else:
                        draft = dict(body)
                        if draft.get("id") and (not str(draft.get("api_key") or "").strip() or "****" in str(draft.get("api_key") or "")):
                            cur = eng.store.get_llm_provider(int(draft["id"]))
                            if cur:
                                draft["api_key"] = cur.get("api_key") or ""
                        res = eng.llm.probe_provider(draft, persist=False)
                    return self._send_json({
                        "ok": bool(res.get("ok")),
                        "probe": res,
                        "llm_pool": eng.store.llm_pool_summary(),
                        "readiness": eng.check_ready_to_chat()[1],
                    })

                if p == "/api/providers/probe_all":
                    kind = body.get("kind") or None
                    results = eng.llm.probe_all(kind=kind, only_untested_or_failed=False)
                    return self._send_json({
                        "ok": True,
                        "results": results,
                        "llm_pool": eng.store.llm_pool_summary(),
                        "readiness": eng.check_ready_to_chat()[1],
                    })

                self.send_error(404)

        self._httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="twin-panel", daemon=True)
        self._thread.start()
        url = f"http://{self.host}:{self.port}"
        if open_app_window:
            self._open_edge_app(url)
        return url

    @staticmethod
    def _open_edge_app(url: str) -> None:
        for ep in (
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        ):
            if os.path.isfile(ep):
                try:
                    subprocess.Popen([ep, f"--app={url}", "--window-size=1400,880"], close_fds=True)
                    return
                except Exception:
                    continue

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
