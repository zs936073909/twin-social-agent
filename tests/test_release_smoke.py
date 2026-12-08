"""GitHub Release 离线零密钥全链路冒烟测试（零个人信息、零外部 API 消耗，任何人 clone 后均可一键验证）。"""
from __future__ import annotations

import base64
import io
import json
import tempfile
import threading
import time
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from twin.analytics import compute_contact_telemetry
from twin.config import Config, load
from twin.engine import TwinEngine
from twin.guards import (
    can_auto_proactive,
    check_cross_contact_leak,
    sanitize_and_cap_replies,
    validate_gen_image_prompt,
)
from twin.kb import KnowledgeBase, extract_text_from_uploaded_file
from twin.llm import LLMClient, fetch_remote_models, normalize_base_url
from twin.mcp_server import TwinMCPHandler
from twin.media import MediaManager
from twin.panel import PanelServer
from twin.store import Store
from twin.transport import FakeTransport

TINY_PNG_B64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"


def _make_docx_bytes(lines: list[str]) -> bytes:
    buf = io.BytesIO()
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in lines)
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}</w:body></w:document>"
    )
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", xml.encode("utf-8"))
    return buf.getvalue()


def _start_mock_relay() -> tuple[ThreadingHTTPServer, int, dict[str, int]]:
    hits: dict[str, int] = {}

    class H(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            if self.path.endswith("/models"):
                raw = json.dumps({"data": [{"id": "demo-fast"}, {"id": "demo-backup"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(raw)
                return
            self.send_error(404)

        def do_POST(self):
            ln = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(ln).decode() or "{}") if ln else {}
            model = str(body.get("model") or "")
            hits[self.path + ":" + model] = hits.get(self.path + ":" + model, 0) + 1
            if self.path.startswith("/err401/"):
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"error":{"message":"invalid_api_key"}}')
                return
            if self.path.startswith("/fakehtml/"):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"<!doctype html><html><body>Fake 200</body></html>")
                return
            content = json.dumps({"ok": True, "echo_model": model})
            if body.get("stream"):
                chunk = f'data: {json.dumps({"choices": [{"delta": {"content": content}}]})}\n\ndata: [DONE]\n\n'.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(chunk)
            else:
                raw = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port, hits


def run_smoke():
    # 1. URL 规范化 + 反话痨单气泡 + 生图底线校验
    assert normalize_base_url("relay.example.com") == "https://relay.example.com/v1"
    assert normalize_base_url("https://relay.example.com/v1/chat/completions/") == "https://relay.example.com/v1"
    assert sanitize_and_cap_replies(["上午忙得头疼", "上午看报表看到头疼", "中午随便吃点"], {"period_end_ratio": 0.02}, is_proactive=True) == ["上午忙得头疼"]
    assert not validate_gen_image_prompt("selfie", "本人自拍")[0]
    assert not validate_gen_image_prompt("food", "红烧牛肉面，不要出现任何人物和自拍")[0]
    assert not validate_gen_image_prompt("scenery", "傍晚街角晚霞，无人物，有个人影")[0]
    assert validate_gen_image_prompt("food", "热气腾腾的牛肉面和冰美式放在木质餐桌上")[0]
    print("[PASS] 1. URL 纠错 + 反话痨单气泡去重 + 无人像生图底线校验通过")

    # 2. 10 部内置著作 RAG 与 .docx 零依赖文本提取
    kb = KnowledgeBase()
    summ = kb.summary()
    assert summ["books_count"] >= 10 and summ["chunks_count"] >= 40, summ
    hits_kb = kb.retrieve("她刚加班完很累防备心重，怎么先卸刹车", top_k=3)
    assert len(hits_kb) >= 1 and hits_kb[0]["score"] > 0.1, hits_kb
    assert kb.retrieve("量子力学薛定谔方程推导", top_k=3) == [] or kb.retrieve("量子力学薛定谔方程推导", top_k=3)[0]["score"] < hits_kb[0]["score"]
    docx_txt = extract_text_from_uploaded_file("sample.docx", _make_docx_bytes(["第一段测试笔记内容超过四十个字符用于验证零依赖解析能力。"]))
    assert "零依赖解析能力" in docx_txt
    print(f"[PASS] 2. 10 部经典书库 RAG ({summ['books_count']}部/{summ['chunks_count']}段, {summ['backend']}) + .docx 解析通过")

    # 3. 中转站多模型批量入池 + 假200拦截 + 401熔断无缝切备胎 + 量化遥测 + 方案 B MCP v0.5.0 热整改方案 A
    cfg = load()
    mock_srv, mock_port, hits = _start_mock_relay()
    try:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            store = Store(db_path=td_p / "smoke.sqlite3", facts_path=td_p / "facts.md")
            try:
                fake = FakeTransport()
                engine = TwinEngine(
                    Config(raw={"llm": {"model": ""}, "image": {"model": ""}}, contacts=[]),
                    store,
                    fake,
                    kb=kb,
                    media=MediaManager(cfg, store, real_dir=td_p / "photos"),
                )
                llm = engine.llm

                # 假 200 HTML 拦截
                p_html = store.save_llm_provider({"name": "假200", "base_url": f"http://127.0.0.1:{mock_port}/fakehtml/v1", "api_key": "sk-x", "model": "x", "priority": 5})
                assert not llm.probe_provider(p_html, persist=True)["ok"]
                store.delete_llm_provider(p_html["id"])

                # 401 -> 自动切换健康备胎 + 批量多选模型
                p401 = store.save_llm_provider({"name": "坏Key401", "base_url": f"http://127.0.0.1:{mock_port}/err401/v1", "api_key": "sk-bad", "model": "bad", "priority": 10})
                models_res = fetch_remote_models(f"http://127.0.0.1:{mock_port}/good/v1", "sk-demo")
                assert models_res["ok"] and len(models_res["models"]) == 2
                saved = store.batch_save_llm_providers(
                    {"name_prefix": "测试中转", "base_url": f"http://127.0.0.1:{mock_port}/good/v1", "api_key": "sk-demo"},
                    models_res["models"],
                )
                assert len(saved) == 2
                out1, _, _ = llm.call_json([{"role": "user", "content": "ping"}])
                assert out1["ok"] is True and store.get_llm_provider(p401["id"])["status"] == "unhealthy"
                print("[PASS] 3. 假200拦截 + 401分级熔断切换 + 单源多选批量入池通过")

                # 启动方案 A 面板 + 方案 B MCP v0.5.0 实时热整改闭环
                srv = PanelServer(engine)
                srv.port = 18771
                url = srv.start(open_app_window=False)
                try:
                    mcp = TwinMCPHandler(use_fake_transport=True, store=store, media=engine.media, panel_url=url)
                    tools = mcp.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})["result"]["tools"]
                    assert len(tools) == 11

                    # 填主人画像 + 逐张真图
                    p_img = td_p / "photos" / "coffee.png"
                    p_img.parent.mkdir(parents=True, exist_ok=True)
                    p_img.write_bytes(base64.b64decode(TINY_PNG_B64))
                    upd = mcp.call_tool("twin_update_owner_profile", {
                        "nickname": "阿泽", "city": "杭州", "occupation": "软件工程师",
                        "personality": "简短幽默有边界", "hobbies": "夜跑、手冲咖啡",
                        "register_photos": [{"path": str(p_img), "category": "food", "caption": "手冲冰美式"}],
                    })
                    assert upd["readiness"]["ready"] is True

                    # 量化遥测 + 静默拒纳脱敏 + 防串线 + 热整改方案 A
                    mcp.transport.inject_message("wxid_demo_linxia", "wxid_demo_linxia", "哈哈你推荐的咖啡店好棒，周末还想去！")
                    ctx = mcp.call_tool("twin_fetch_contact_context", {"target": "林夏"})
                    assert ctx["ok"] and ctx["telemetry"]["scores"]["curiosity_warmth"] >= 50
                    mcp.call_tool("twin_fetch_contact_context", {"target": "老周"})

                    saved_d = mcp.call_tool("twin_save_contact_dossier", {
                        "wxid": "wxid_demo_linxia",
                        "expectation_adopted": False,
                        "persona_portrait": "不采纳因为预期过高。偏开朗主动，喜欢咖啡与探店。",
                    })
                    assert "不采纳" not in saved_d["contact"]["persona_portrait"]

                    leak = mcp.call_tool("twin_send_confirmed", {"wxid": "wxid_demo_linxia", "text": "老周说这家店不好喝"})
                    assert leak["ok"] is False and "防串线" in leak["error"]

                    sent = mcp.call_tool("twin_send_confirmed", {"wxid": "wxid_demo_linxia", "text": "那下回带你试隐藏菜单"})
                    assert sent["ok"] is True

                    tune = mcp.call_tool("twin_live_tune_plan_a", {
                        "custom_directives": "回复保持极简松弛，不用感叹号",
                        "max_daily_proactive_global": 5,
                        "note": "冒烟测试实时热整改",
                    })
                    assert tune["ok"] and tune["hot_applied_via"] == "plan_a_live_http"
                    st_req = urllib.request.Request(url + "/api/state", headers={"X-Twin-Token": srv.token})
                    st = json.loads(urllib.request.urlopen(st_req, timeout=5).read().decode())
                    assert "不用感叹号" in st["live_tuning"]["custom_directives"]
                    assert all("api_key" not in p for p in st["llm_providers"])
                    print("[PASS] 4. 方案 B MCP v0.5.0 (11工具) + 量化遥测 + 静默拒纳 + 防串线 + 方案 A 零重启热整改全部通过")
                finally:
                    srv.stop()
            finally:
                store.close()
    finally:
        mock_srv.shutdown()


if __name__ == "__main__":
    run_smoke()
