"""Twin 本地 HTTP 后端服务（v7）：
- 安全加固：仅接受 X-Twin-Token 请求头（移除 ?token= query）、CSP/nosniff/XFO 安全头、
  /api/window_closing 恢复 token 校验、统一 JSON 400/409/413 错误处理、ETag/304 静态缓存；
- 性能优化：静态元数据迁至 /api/bootstrap，/api/state 走 engine.state_snapshot() 无 N+1；
- 全闭环 API：开环生命周期、草稿微调/带图确认发送、隐私脱敏配置、今日手动日程、在线热备、
  联系人彻底清理、误伤撤销豁免、富媒体适配器只读探测与效果反馈指标。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import mimetypes
import os
import subprocess
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from twin.config import DATA
from twin.llm import PROVIDER_PRESETS, fetch_remote_models, normalize_base_url
from twin.media_adapters import get_media_adapters_status
from twin.privacy import to_bool
from twin.social_os import (
    apply_drop,
    build_overview,
    chat_advisor,
    compute_tone_mirror,
    detect_platform_from_url,
    generate_tone_variants,
    ingest_drop,
    recommend_ammo_for_contact,
)
from twin.storage.secrets import load_or_create_panel_token

log = logging.getLogger("twin.panel")
STATIC_DIR = Path(__file__).resolve().parent / "static"
TOKEN_FILE = DATA / "panel.token"
MAX_POST_BYTES = 8 * 1024 * 1024  # 8MB
CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' 'unsafe-eval'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' blob: data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'"
)


def _safe_int_param(val: Any, name: str) -> int:
    if isinstance(val, bool):
        raise TypeError(f"参数 {name} 必须是整数")
    try:
        return int(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"参数 {name} 必须是整数") from exc


def _require_str(body: dict[str, Any], name: str, max_len: int = 4000) -> str:
    raw = body.get(name)
    if not isinstance(raw, str):
        raise TypeError(f"缺少必填参数 {name} 或类型非法")
    val = raw.strip()
    if not val:
        raise ValueError(f"缺少必填参数 {name}")
    if max_len > 0 and len(val) > max_len:
        raise ValueError(f"参数 {name} 长度不能超过 {max_len} 字")
    return val


def _opt_str(body: dict[str, Any], name: str, default: str = "", max_len: int = 0) -> str:
    raw = body.get(name)
    if raw is None:
        return default
    if not isinstance(raw, str):
        raise TypeError(f"参数 {name} 必须是字符串")
    val = raw.strip()
    if max_len > 0 and len(val) > max_len:
        raise ValueError(f"参数 {name} 长度不能超过 {max_len} 字")
    return val or default


class PanelServer:
    def __init__(self, engine, on_shutdown=None):
        self.engine = engine
        self.host = str(engine.cfg.get("panel", "host", "127.0.0.1"))
        self.port = int(engine.cfg.get("panel", "port", 8765))
        self._on_shutdown = on_shutdown
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._closing_deadline: float = 0.0
        cfg_token = str(self.engine.cfg.get("panel", "token", "") or "").strip()
        self.token = load_or_create_panel_token(TOKEN_FILE, configured=cfg_token)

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

        def _window_close_watchdog() -> None:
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

            def _add_security_headers(self) -> None:
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "same-origin")
                self.send_header("Content-Security-Policy", CSP_HEADER)

            def _host_ok(self) -> bool:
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
                return bool(supplied) and hmac.compare_digest(supplied, panel_self.token)

            def _send_json(self, obj: dict[str, Any], code: int = 200) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self._add_security_headers()
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _send_bytes(self, data: bytes, ctype: str, filename: str) -> None:
                self.send_response(HTTPStatus.OK)
                self._add_security_headers()
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _send_file(self, path: Path, cache: str = "no-cache") -> None:
                if not path.is_file():
                    self._send_json({"ok": False, "error": "资源不存在"}, 404)
                    return
                data = path.read_bytes()
                etag = f'"{hashlib.sha256(data).hexdigest()[:16]}"'
                if self.headers.get("If-None-Match") == etag:
                    self.send_response(HTTPStatus.NOT_MODIFIED)
                    self._add_security_headers()
                    self.send_header("ETag", etag)
                    self.send_header("Cache-Control", cache)
                    self.end_headers()
                    return
                ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
                if ctype.startswith("text/") or ctype.endswith(("javascript", "json")):
                    ctype += "; charset=utf-8"
                self.send_response(HTTPStatus.OK)
                self._add_security_headers()
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", cache)
                self.send_header("ETag", etag)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _read_json_body(self) -> dict[str, Any]:
                raw_ln = self.headers.get("Content-Length") or "0"
                try:
                    ln = int(raw_ln)
                except ValueError as exc:
                    raise ValueError("Content-Length 非法") from exc
                if ln < 0:
                    raise ValueError("Content-Length 非法")
                if ln > MAX_POST_BYTES:
                    raise OverflowError("请求体超过 8MB 上限")
                if ln == 0:
                    return {}
                raw = self.rfile.read(ln)
                try:
                    parsed = json.loads(raw.decode("utf-8") or "{}")
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ValueError(f"请求体不是合法 JSON：{exc}") from exc
                if not isinstance(parsed, dict):
                    raise TypeError("请求体 JSON 顶层必须是对象")
                return parsed

            def do_GET(self):
                try:
                    self._handle_get()
                except KeyError as exc:
                    self._send_json({"ok": False, "error": f"缺少必填字段 {exc}"}, 400)
                except LookupError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 404)
                except (ValueError, TypeError) as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                except Exception:
                    log.exception("GET %s 未捕获异常", self.path)
                    self._send_json({"ok": False, "error": "服务端内部错误"}, 500)

            def _handle_get(self) -> None:
                parsed = urlparse(self.path)
                if not self._host_ok():
                    self._send_json({"ok": False, "error": "非法 Host"}, 403)
                    return

                if parsed.path == "/favicon.ico":
                    self.send_response(HTTPStatus.NO_CONTENT)
                    self._add_security_headers()
                    self.end_headers()
                    return

                if parsed.path == "/api/bootstrap":
                    if not self._origin_ok(strict=False):
                        self._send_json({"ok": False, "error": "非法 Origin"}, 403)
                        return
                    return self._send_json({
                        "token": panel_self.token,
                        "llm_presets": PROVIDER_PRESETS,
                        "root_dir": root_dir,
                        "python_exe": py_exe,
                        "kb_backend": eng.kb.backend,
                        "version": "7.3.0",
                    })

                if parsed.path.startswith("/api/") and not self._token_ok():
                    self._send_json({"ok": False, "error": "鉴权失败（缺少或无效的 X-Twin-Token）"}, 401)
                    return

                if parsed.path in ("/", "/desk"):
                    # 默认入口：对话式回复台（只管「她说了什么 → 你想怎么回 → 确认发出」）
                    eng.ui_ever_connected = True
                    eng.last_ui_heartbeat = time.time()
                    panel_self._closing_deadline = 0.0
                    self._send_file(STATIC_DIR / "desk.html", cache="no-cache")
                    return

                if parsed.path == "/classic":
                    # 旧版完整控制台（遥测 / 策略 / 供应商 / 相册 / 书库等），保留入口不废弃
                    eng.ui_ever_connected = True
                    eng.last_ui_heartbeat = time.time()
                    panel_self._closing_deadline = 0.0
                    self._send_file(STATIC_DIR / "index.html", cache="no-cache")
                    return

                if parsed.path.startswith("/static/"):
                    rel = parsed.path[len("/static/") :]
                    target = (STATIC_DIR / rel).resolve()
                    try:
                        target.relative_to(STATIC_DIR.resolve())
                    except ValueError:
                        self._send_json({"ok": False, "error": "非法静态路径"}, 403)
                        return
                    cache_hdr = "public, max-age=86400" if rel.startswith("vendor/") else "no-cache"
                    self._send_file(target, cache=cache_hdr)
                    return

                if parsed.path == "/api/photo/raw":
                    qs = parse_qs(parsed.query)
                    req_p = Path((qs.get("path") or [""])[0]).resolve()
                    allowed_paths = {Path(x["path"]).resolve() for x in eng.store.list_real_catalog()}
                    if req_p not in allowed_paths or not req_p.is_file():
                        self._send_json({"ok": False, "error": "照片不存在"}, 404)
                        return
                    self._send_file(req_p, cache="private, max-age=3600")
                    return

                if parsed.path == "/api/desk":
                    qs = parse_qs(parsed.query)
                    return self._send_json(eng.desk_snapshot(cur_wxid=(qs.get("wxid") or [""])[0]))

                if parsed.path == "/api/state":
                    eng.ui_ever_connected = True
                    eng.last_ui_heartbeat = time.time()
                    panel_self._closing_deadline = 0.0
                    qs = parse_qs(parsed.query)
                    wxid = (qs.get("wxid") or [""])[0]
                    return self._send_json(eng.state_snapshot(cur_wxid=wxid))

                if parsed.path == "/api/agent/inspect":
                    _, readiness = eng.check_ready_to_chat()
                    return self._send_json({
                        "ok": True,
                        "plan_a_running": True,
                        "readiness": readiness,
                        "auto_enabled": eng.store.auto_enabled,
                        "llm_pool": eng.store.llm_pool_summary(),
                        "live_tuning": eng.store.get_live_tuning(),
                        "privacy_config": eng.store.get_privacy_redaction_config(),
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
                    lim_raw = (qs.get("limit") or ["100"])[0]
                    lim = min(150, max(20, _safe_int_param(lim_raw, "limit")))
                    rd_raw = (qs.get("recent_days") or [""])[0].strip()
                    recent_days = int(rd_raw) if rd_raw.isdigit() else None
                    managed_ids = {c["wxid"] for c in eng.store.list_contacts_light()}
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

                if parsed.path == "/api/settings/privacy":
                    return self._send_json({"ok": True, "privacy_config": eng.store.get_privacy_redaction_config()})

                if parsed.path == "/api/settings/media_adapters":
                    return self._send_json({"ok": True, "capabilities": get_media_adapters_status(eng.cfg)})

                if parsed.path == "/api/timeline":
                    qs = parse_qs(parsed.query)
                    day = (qs.get("day") or [time.strftime("%Y-%m-%d")])[0]
                    return self._send_json({"ok": True, "day": day, "items": eng.store.list_today_timeline(day)})

                if parsed.path == "/api/backup/export":
                    qs = parse_qs(parsed.query)
                    inc_sec = (qs.get("include_secrets") or ["0"])[0] == "1"
                    rep = eng.store.export_backup(dest_path=None, include_secrets=inc_sec)
                    return self._send_bytes(rep["bytes"], "application/zip", rep["filename"])

                if parsed.path == "/api/analytics/feedback":
                    qs = parse_qs(parsed.query)
                    days = max(1, min(365, _safe_int_param((qs.get("days") or ["30"])[0], "days")))
                    wxid = (qs.get("wxid") or [""])[0]
                    return self._send_json({"ok": True, **eng.store.get_feedback_metrics(days=days, wxid=wxid)})

                # ---------------- Twin v2 Personal Social OS ----------------
                if parsed.path == "/api/social_os/overview":
                    return self._send_json(build_overview(eng.store))

                if parsed.path == "/api/social_os/tone":
                    qs = parse_qs(parsed.query)
                    wxid = (qs.get("wxid") or [""])[0].strip()
                    if not wxid:
                        raise ValueError("缺少必填参数 wxid")
                    return self._send_json({"ok": True, **compute_tone_mirror(eng.store, wxid)})

                if parsed.path == "/api/social_os/ammo/recommend":
                    qs = parse_qs(parsed.query)
                    wxid = (qs.get("wxid") or [""])[0].strip()
                    if not wxid:
                        raise ValueError("缺少必填参数 wxid")
                    lim = max(1, min(10, _safe_int_param((qs.get("limit") or ["3"])[0], "limit")))
                    return self._send_json({"ok": True, "items": recommend_ammo_for_contact(eng.store, wxid, limit=lim)})

                self._send_json({"ok": False, "error": "接口不存在"}, 404)

            def do_POST(self):
                try:
                    self._handle_post()
                except OverflowError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 413)
                except FileExistsError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 409)
                except KeyError as exc:
                    self._send_json({"ok": False, "error": f"缺少必填字段 {exc}"}, 400)
                except LookupError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 404)
                except (ValueError, TypeError) as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                except Exception:
                    log.exception("POST %s 未捕获异常", self.path)
                    self._send_json({"ok": False, "error": "服务端内部错误"}, 500)

            def _handle_post(self) -> None:
                p = urlparse(self.path).path
                if not self._host_ok():
                    self._send_json({"ok": False, "error": "非法 Host"}, 403)
                    return
                if not self._token_ok():
                    self._send_json({"ok": False, "error": "鉴权失败（缺少或无效的 X-Twin-Token）"}, 401)
                    return
                ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if ctype != "application/json" or not self._origin_ok(strict=False):
                    self._send_json({"ok": False, "error": "仅接受同源 application/json 请求"}, 403)
                    return

                body = self._read_json_body()

                # 关窗信标现已改用 fetch(..., { keepalive: true, headers: X-Twin-Token })，与其它接口一致强制鉴权
                if p == "/api/window_closing":
                    if eng.store.exit_on_window_close:
                        panel_self._closing_deadline = time.time() + 5.0
                    return self._send_json({"ok": True})

                if p == "/api/shutdown":
                    self._send_json({"ok": True})
                    panel_self._trigger_shutdown("用户点击退出程序")
                    return

                if p == "/api/master_switch":
                    want_on = to_bool(body.get("enabled"), False)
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
                    eng.store.set_kv("exit_on_window_close", "1" if to_bool(body.get("exit_on_close"), False) else "0")
                    panel_self._closing_deadline = 0.0
                    return self._send_json({"ok": True})

                if p == "/api/owner":
                    prof = eng.store.save_owner_profile(body)
                    return self._send_json({"ok": True, "owner_profile": prof, "readiness": eng.check_ready_to_chat()[1]})

                if p == "/api/owner/rescan_style":
                    return self._send_json({"ok": True, "style": eng.rescan_style()})

                if p == "/api/settings/privacy":
                    return self._send_json({"ok": True, "privacy_config": eng.store.save_privacy_redaction_config(body)})

                if p == "/api/timeline/save":
                    day = str(body.get("day") or time.strftime("%Y-%m-%d")).strip()
                    slot = str(body.get("slot") or "today").strip()
                    fact = _require_str(body, "fact")
                    if body.get("id"):
                        item = eng.store.update_today_anchor(_safe_int_param(body["id"], "id"), slot, fact)
                    else:
                        item = eng.store.add_today_anchor(day, slot, fact, source="manual")
                    return self._send_json({"ok": bool(item), "item": item, "items": eng.store.list_today_timeline(day)})

                if p == "/api/timeline/delete":
                    eid = _safe_int_param(body["id"], "id")
                    ok = eng.store.delete_today_anchor(eid)
                    return self._send_json({"ok": ok})

                if p == "/api/photo/policy":
                    pol = eng.store.save_photo_policy(body)
                    return self._send_json({"ok": True, "photo_policy": pol, "readiness": eng.check_ready_to_chat()[1]})

                if p == "/api/photo/upload":
                    items = body.get("items")
                    if isinstance(items, list):
                        saved_list = []
                        for it in items:
                            if not isinstance(it, dict):
                                raise TypeError("items 元素必须是对象")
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
                        return self._send_json({"ok": False, "error": "已有 AI 生图任务在运行，请稍候"}, 409)
                    cnt = max(1, min(6, _safe_int_param(body.get("count") or 2, "count")))
                    food_p = str(body.get("food_pref") or "")
                    scene_p = str(body.get("scene_pref") or "")
                    vibe_p = str(body.get("vibe_pref") or "")

                    def _bg_gen() -> None:
                        def _upd(st_dict):
                            eng.photo_gen_status = st_dict

                        try:
                            eng.media.plan_and_backfill_photos(
                                eng.llm, eng.store.get_owner_profile(), cnt, food_p, scene_p, vibe_p, on_progress=_upd
                            )
                        except Exception as e:  # noqa: BLE001
                            eng.photo_gen_status = {"running": False, "step": f"生图异常: {e}", "done": 0, "total": cnt}

                    threading.Thread(target=_bg_gen, name="ai-photo-backfill", daemon=True).start()
                    return self._send_json({"ok": True})

                if p == "/api/photo/regen":
                    if eng.photo_gen_status.get("running"):
                        return self._send_json({"ok": False, "error": "已有生图任务进行中"}, 409)
                    old_path = str(body.get("path") or "")
                    cat = str(body.get("category") or "food")
                    cap = str(body.get("caption") or "日常美食实拍")

                    def _bg_one() -> None:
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
                        except Exception as e:  # noqa: BLE001
                            eng.photo_gen_status = {"running": False, "step": f"重绘异常: {e}", "done": 0, "total": 1}

                    threading.Thread(target=_bg_one, name="ai-photo-regen", daemon=True).start()
                    return self._send_json({"ok": True})

                if p == "/api/photo/delete":
                    try:
                        eng.store.delete_real_photo(_require_str(body, "path"))
                    except ValueError as e:
                        return self._send_json({"ok": False, "error": str(e)}, 403)
                    return self._send_json({"ok": True})

                if p == "/api/contact/add":
                    res = eng.add_and_analyze_contact(
                        label_or_wxid=_require_str(body, "target"),
                        goal_expectation=str(body.get("goal_expectation") or ""),
                        background=str(body.get("background") or ""),
                        run_llm_analysis=True,
                        relation_type=str(body.get("relation_type") or "dating"),
                    )
                    return self._send_json(res)

                if p == "/api/contact/update":
                    c = eng.store.update_contact_dossier(_require_str(body, "wxid"), body)
                    return self._send_json({"ok": True, "contact": c})

                if p == "/api/contact/remove":
                    wxid = _require_str(body, "wxid")
                    eng.dismiss_draft(wxid, clear_pending=True)
                    eng.store.remove_contact(wxid)
                    return self._send_json({"ok": True})

                if p == "/api/contact/purge":
                    wxid = _require_str(body, "wxid")
                    res = eng.purge_contact(wxid, purge_timeline_refs=to_bool(body.get("purge_timeline_refs"), False))
                    return self._send_json(res, 409 if res.get("code") == "busy" else 200)

                if p == "/api/contact/open_loop/save":
                    wxid = _require_str(body, "wxid")
                    item = eng.store.upsert_open_loop(wxid, body)
                    return self._send_json({"ok": bool(item), "open_loop": item, "contact": eng.store.get_contact(wxid)})

                if p == "/api/contact/open_loop/done":
                    wxid = _require_str(body, "wxid")
                    ref = str(body.get("id") or body.get("event") or "").strip()
                    if not ref:
                        raise ValueError("缺少开环 id 或 event")
                    item = eng.store.mark_open_loop_done(
                        wxid, ref, status=str(body.get("status") or "done"), reason=str(body.get("reason") or "")
                    )
                    return self._send_json({"ok": bool(item), "open_loop": item, "contact": eng.store.get_contact(wxid)})

                if p == "/api/contact/open_loop/delete":
                    wxid = _require_str(body, "wxid")
                    ref = str(body.get("id") or body.get("event") or "").strip()
                    if not ref:
                        raise ValueError("缺少开环 id 或 event")
                    ok = eng.store.delete_open_loop(wxid, ref)
                    return self._send_json({"ok": ok, "contact": eng.store.get_contact(wxid)})

                if p == "/api/chat/rehearse":
                    wxid = str(body.get("wxid") or "").strip()
                    sim_msg = str(body.get("message") or "").strip()
                    if not wxid or not sim_msg:
                        return self._send_json({"ok": False, "error": "请选择联系人并输入模拟消息"}, 400)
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
                    distill = to_bool(body.get("distill"), False)
                    try:
                        res = eng.kb.ingest_book_text(
                            fn, content=content, raw_b64=raw_b64, llm=eng.llm if distill else None, distill=distill
                        )
                        return self._send_json({"ok": True, **res})
                    except Exception as e:  # noqa: BLE001
                        return self._send_json({"ok": False, "error": str(e)}, 400)

                if p == "/api/kb/delete_book":
                    try:
                        return self._send_json(eng.kb.delete_book(_require_str(body, "file")))
                    except Exception as e:  # noqa: BLE001
                        return self._send_json({"ok": False, "error": str(e)}, 400)

                if p == "/api/kb/reload":
                    eng.kb.reload()
                    return self._send_json({"ok": True, "kb_summary": eng.kb.summary()})

                if p == "/api/analysis/contact":
                    try:
                        return self._send_json(eng.analyze_contact_high_dim(_require_str(body, "wxid")))
                    except Exception as e:  # noqa: BLE001
                        return self._send_json({"ok": False, "error": str(e)})

                if p == "/api/analysis/global":
                    try:
                        return self._send_json(eng.analyze_global_portfolio())
                    except Exception as e:  # noqa: BLE001
                        return self._send_json({"ok": False, "error": str(e)})

                if p == "/api/agent/tune":
                    actor = str(body.get("actor") or "agent")
                    return self._send_json(eng.apply_live_agent_tuning(body, actor=actor))

                if p == "/api/alert/fact":
                    return self._send_json(
                        eng.answer_missing_fact_and_resume(_safe_int_param(body["alert_id"], "alert_id"), str(body["answer"]))
                    )

                if p == "/api/alert/send":
                    aid = _safe_int_param(body["alert_id"], "alert_id")
                    txt = str(body.get("text") or "").strip()
                    al = eng.store.get_alert(aid)
                    if not al or not txt:
                        return self._send_json({"ok": False, "error": "提醒不存在或内容为空"}, 400)
                    res = eng.confirm_send_text(
                        al["wxid"],
                        txt,
                        allow_leak_override=to_bool(body.get("allow_leak_override"), False),
                        record_draft_edit=False,
                    )
                    if res.get("ok"):
                        eng.store.resolve_alert(aid, f"本人确认发送：{txt}", mark_intervened=True)
                    code = 200 if res.get("ok") else (409 if res.get("code") in ("busy", "cross_contact_leak") else 400)
                    return self._send_json(res, code)

                if p == "/api/alert/dismiss":
                    eng.store.resolve_alert(_safe_int_param(body["alert_id"], "alert_id"), "本人已知悉并自行处理", mark_intervened=True)
                    return self._send_json({"ok": True})

                if p == "/api/alert/exempt":
                    aid = _safe_int_param(body["alert_id"], "alert_id")
                    return self._send_json(
                        eng.undo_alert_false_positive(
                            aid,
                            add_exemption=to_bool(body.get("add_exemption"), True),
                            phrase=str(body.get("phrase") or ""),
                            resume=to_bool(body.get("resume"), True),
                        )
                    )

                if p == "/api/draft/generate":
                    return self._send_json(
                        eng.generate_draft(
                            _require_str(body, "wxid"),
                            str(body.get("kind") or "reply"),
                            instruction=str(body.get("instruction") or ""),
                            regenerate=to_bool(body.get("regenerate"), False),
                        )
                    )

                if p == "/api/draft/send":
                    wxid = _require_str(body, "wxid")
                    is_proactive_val = (
                        to_bool(body.get("is_proactive"), False)
                        if ("is_proactive" in body and body.get("is_proactive") is not None)
                        else None
                    )
                    res = eng.confirm_send_text(
                        wxid,
                        str(body.get("text") or ""),
                        photo_path=str(body.get("photo_path") or ""),
                        is_proactive=is_proactive_val,
                        expected_draft_id=str(body.get("draft_id") or ""),
                        expected_last_seq=_safe_int_param(body["expected_last_seq"], "expected_last_seq") if body.get("expected_last_seq") is not None else None,
                        allow_stale=to_bool(body.get("allow_stale"), False),
                        allow_leak_override=to_bool(body.get("allow_leak_override"), False),
                    )
                    code = 200 if res.get("ok") else (409 if res.get("code") in ("busy", "stale_draft", "stale_thread", "cross_contact_leak") else 400)
                    return self._send_json(res, code)

                if p == "/api/draft/dismiss":
                    return self._send_json(
                        eng.dismiss_draft(_require_str(body, "wxid"), clear_pending=to_bool(body.get("clear_pending"), False))
                    )

                if p == "/api/contact/backfill_facts":
                    return self._send_json(eng.backfill_contact_facts(_require_str(body, "wxid")))

                if p == "/api/takeover":
                    wxid = _require_str(body, "wxid")
                    if to_bool(body.get("takeover"), False):
                        eng.store.set_takeover(wxid, 24.0, "你在控制台点击了「我来接管」")
                    else:
                        eng.store.mark_stopped(wxid, False)
                        eng.store.set_takeover(wxid, 0.0, "")
                    return self._send_json({"ok": True})

                if p == "/api/flush":
                    wxid = _require_str(body, "wxid")
                    if eng.store.mode == "confirm":
                        return self._send_json(eng.generate_draft(wxid, "reply"))
                    with eng._lock:
                        pb = eng.pending.pop(wxid, None)
                    if pb:
                        res = eng.process_contact_turn(wxid, "inbound_batch", pb.messages)
                        eng.store.complete_pending_batch(wxid, max_seq=pb.max_seq)
                        return self._send_json(res)
                    return self._send_json({"status": "nothing_pending"})

                if p == "/api/proactive":
                    wxid = _require_str(body, "wxid")
                    if eng.store.mode == "confirm":
                        return self._send_json(eng.generate_draft(wxid, "proactive"))
                    return self._send_json(eng.process_contact_turn(wxid, "proactive", []))

                if p == "/api/review":
                    return self._send_json(eng.run_daily_review())

                # ---------------- 多供应商 / 中转站渠道 API ----------------
                if p == "/api/providers/save":
                    data = dict(body)
                    if data.get("base_url"):
                        data["base_url"] = normalize_base_url(str(data["base_url"]))
                    if not data.get("base_url") or not str(data.get("model") or "").strip():
                        return self._send_json({"ok": False, "error": "Base URL 和模型 ID 不能为空"}, 400)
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
                        return self._send_json({"ok": False, "error": "Base URL 不能为空且请至少勾选 1 个模型"}, 400)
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
                    eng.store.delete_llm_provider(_safe_int_param(body["id"], "id"))
                    return self._send_json({
                        "ok": True,
                        "llm_pool": eng.store.llm_pool_summary(),
                        "readiness": eng.check_ready_to_chat()[1],
                    })

                if p == "/api/providers/toggle":
                    pid = _safe_int_param(body["id"], "id")
                    cur = eng.store.get_llm_provider(pid)
                    if not cur:
                        return self._send_json({"ok": False, "error": "渠道不存在"}, 404)
                    cur["enabled"] = to_bool(body.get("enabled"), False)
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
                    ids = [_safe_int_param(x, "ids[]") for x in (body.get("ids") or [])]
                    eng.store.reorder_llm_providers(ids)
                    return self._send_json({"ok": True})

                if p == "/api/providers/routing":
                    return self._send_json({"ok": True, "routing": eng.store.save_llm_routing_config(body)})

                if p == "/api/providers/fetch_models":
                    base_url = str(body.get("base_url") or "")
                    api_key = str(body.get("api_key") or "")
                    if body.get("id") and (not api_key or "****" in api_key):
                        cur = eng.store.get_llm_provider(_safe_int_param(body["id"], "id"))
                        if cur:
                            api_key = str(cur.get("api_key") or "")
                            base_url = base_url or str(cur.get("base_url") or "")
                    return self._send_json(fetch_remote_models(base_url, api_key))

                if p == "/api/providers/probe":
                    if body.get("id") and not body.get("draft_override"):
                        cur = eng.store.get_llm_provider(_safe_int_param(body["id"], "id"))
                        if not cur:
                            return self._send_json({"ok": False, "error": "渠道不存在"}, 404)
                        res = eng.llm.probe_provider(cur, persist=True)
                    else:
                        draft = dict(body)
                        if draft.get("id") and (not str(draft.get("api_key") or "").strip() or "****" in str(draft.get("api_key") or "")):
                            cur = eng.store.get_llm_provider(_safe_int_param(draft["id"], "id"))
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

                # ---------------- Twin v2 Personal Social OS ----------------
                if p == "/api/social_os/drop":
                    return self._send_json(
                        ingest_drop(
                            eng.store,
                            eng.llm,
                            _require_str(body, "raw_text", max_len=4000),
                            wxid=_opt_str(body, "wxid", max_len=128),
                            source_scene=_opt_str(body, "source_scene", max_len=32),
                            use_llm=to_bool(body.get("use_llm"), True),
                        )
                    )

                if p == "/api/social_os/drop/apply":
                    return self._send_json(
                        apply_drop(
                            eng.store,
                            _safe_int_param(body.get("id"), "id"),
                            target_wxid=_opt_str(body, "target_wxid", max_len=128),
                            unbind_contact=to_bool(body.get("unbind_contact"), False),
                            apply_facts=to_bool(body.get("apply_facts"), True),
                            apply_loops=to_bool(body.get("apply_loops"), True),
                            apply_relations=to_bool(body.get("apply_relations"), True),
                            save_as_ammo=to_bool(body.get("save_as_ammo"), False),
                            ammo_vibe=_opt_str(body, "ammo_vibe", default="casual", max_len=32),
                        )
                    )

                if p == "/api/social_os/drop/dismiss":
                    drop = eng.store.update_social_drop_status(_safe_int_param(body.get("id"), "id"), "dismissed")
                    if not drop:
                        return self._send_json({"ok": False, "error": "投喂记录不存在"}, 404)
                    return self._send_json({"ok": True, "drop": drop})

                if p == "/api/social_os/ammo/save":
                    url = _opt_str(body, "url", max_len=1000)
                    plat = _opt_str(body, "source_platform", max_len=32)
                    if not plat or plat == "auto":
                        plat = detect_platform_from_url(url) if url else "note"
                    raw_tags = body.get("tags")
                    if isinstance(raw_tags, str):
                        tags = [x.strip() for x in raw_tags.replace("，", ",").split(",") if x.strip()][:20]
                    elif isinstance(raw_tags, list):
                        tags = [
                            str(x).strip()
                            for x in raw_tags
                            if isinstance(x, (str, int, float)) and not isinstance(x, bool) and str(x).strip()
                        ][:20]
                    else:
                        tags = []
                    item = eng.store.add_ammo_item(
                        title=_require_str(body, "title", max_len=160),
                        url=url,
                        source_platform=plat,
                        summary=_opt_str(body, "summary", max_len=600),
                        tags=tags,
                        vibe=_opt_str(body, "vibe", default="casual", max_len=32),
                    )
                    return self._send_json({"ok": True, "item": item})

                if p == "/api/social_os/ammo/delete":
                    ok = eng.store.delete_ammo_item(_safe_int_param(body.get("id"), "id"))
                    return self._send_json({"ok": ok})

                if p == "/api/social_os/ammo/use":
                    wxid = _require_str(body, "wxid", max_len=128)
                    if not eng.store.get_contact(wxid):
                        raise LookupError(f"联系人不存在：{wxid}")
                    return self._send_json(
                        eng.store.mark_ammo_used(
                            _safe_int_param(body.get("id"), "id"),
                            wxid,
                            caption=_opt_str(body, "caption", max_len=400),
                        )
                    )

                if p == "/api/social_os/relation/save":
                    src_wxid = _require_str(body, "src_wxid", max_len=128)
                    dst_wxid = _require_str(body, "dst_wxid", max_len=128)
                    if not eng.store.get_contact(src_wxid):
                        raise LookupError(f"联系人不存在：{src_wxid}")
                    if not eng.store.get_contact(dst_wxid):
                        raise LookupError(f"联系人不存在：{dst_wxid}")
                    rel = eng.store.save_person_relation(
                        src_wxid=src_wxid,
                        dst_wxid=dst_wxid,
                        relation_kind=_opt_str(body, "relation_kind", default="mutual_friend", max_len=32),
                        note=_opt_str(body, "note", max_len=300),
                        do_not_leak=to_bool(body.get("do_not_leak"), False),
                        overwrite=to_bool(body.get("overwrite"), False),
                    )
                    return self._send_json({"ok": True, "relation": rel})

                if p == "/api/social_os/relation/delete":
                    ok = eng.store.delete_person_relation(_safe_int_param(body.get("id"), "id"))
                    return self._send_json({"ok": ok})

                if p == "/api/social_os/tone/variants":
                    return self._send_json(
                        generate_tone_variants(
                            eng.store,
                            eng.llm,
                            _require_str(body, "wxid", max_len=128),
                            _require_str(body, "message", max_len=1000),
                        )
                    )

                if p == "/api/social_os/tone/record_edit":
                    wxid = _require_str(body, "wxid", max_len=128)
                    if not eng.store.get_contact(wxid):
                        raise LookupError(f"联系人不存在：{wxid}")
                    rec = eng.store.record_tone_edit(
                        wxid=wxid,
                        style_tier=_opt_str(body, "style_tier", default="playful", max_len=32),
                        original_draft=_opt_str(body, "original_draft", max_len=500),
                        final_text=_require_str(body, "final_text", max_len=500),
                        diff_summary=_opt_str(body, "diff_summary", max_len=240),
                    )
                    return self._send_json({"ok": True, "edit": rec})

                if p == "/api/social_os/advisor/chat":
                    hist_raw = body.get("history")
                    hist: list[dict[str, str]] = []
                    if isinstance(hist_raw, list):
                        for h in hist_raw[-20:]:
                            if isinstance(h, dict) and isinstance(h.get("text"), str) and h["text"].strip():
                                role = str(h.get("role") or "user").strip()
                                if role not in ("user", "assistant"):
                                    role = "user"
                                hist.append({"role": role, "text": h["text"].strip()[:400]})
                    return self._send_json(
                        chat_advisor(
                            eng.store,
                            eng.llm,
                            _require_str(body, "message", max_len=1000),
                            wxid=_opt_str(body, "wxid", max_len=128),
                            history=hist,
                        )
                    )

                self._send_json({"ok": False, "error": "接口不存在"}, 404)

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
                except OSError:
                    continue

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
