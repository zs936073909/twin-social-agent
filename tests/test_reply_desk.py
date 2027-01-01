"""回复台（Twin 回复台 / desk.html）接口与静态契约测试。"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from twin.config import Config
from twin.engine import TwinEngine
from twin.media import MediaManager
from twin.panel import PanelServer
from twin.store import Store
from twin.transport import FakeTransport

STATIC_DIR = Path(__file__).resolve().parent.parent / "twin" / "static"


@pytest.fixture()
def desk_env(tmp_path: Path):
    cfg = Config(raw={"llm": {"model": ""}, "image": {"model": ""}}, contacts=[])
    store = Store(db_path=tmp_path / "desk.sqlite3", facts_path=tmp_path / "facts.md")
    fake = FakeTransport()
    eng = TwinEngine(cfg, store, fake, media=MediaManager(cfg, store, real_dir=tmp_path / "photos"), require_llm_gate=False)
    store.upsert_whitelist_contact("wxid_demo_linxia", "林夏")
    store.record_message("wxid_demo_linxia", "in", "你昨天说的那家店我路过了", local_id=201, sort_seq=201)
    store.record_message("wxid_demo_linxia", "out_owner", "哪家？", local_id=202, sort_seq=202)
    store.record_message("wxid_demo_linxia", "in", "就那家巷子里的，热可可不错。你什么时候有空一起去？", local_id=203, sort_seq=203)
    srv = PanelServer(eng)
    srv.port = 0
    srv.start(open_app_window=False)
    base = f"http://127.0.0.1:{srv._httpd.server_address[1]}"
    try:
        yield {"base": base, "srv": srv, "store": store, "eng": eng}
    finally:
        srv.stop()
        store.close()


def _get(url: str, token: str | None = None):
    headers = {"X-Twin-Token": token} if token else {}
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.status, r.read().decode("utf-8")


def test_default_entry_is_desk_and_classic_still_available(desk_env):
    base = desk_env["base"]
    status, html = _get(base + "/")
    assert status == 200
    assert "Twin 回复台" in html
    assert "/static/js/desk.js" in html
    assert 'src="/static/js/desk.js' in html

    status2, classic = _get(base + "/classic")
    assert status2 == 200
    assert "/static/js/app.js" in classic and "Twin 回复台" not in classic

    # 「/desk」是同一页的别名
    status3, alias = _get(base + "/desk")
    assert status3 == 200 and "Twin 回复台" in alias


def test_desk_api_requires_token_and_returns_minimal_snapshot(desk_env):
    base, srv = desk_env["base"], desk_env["srv"]
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(base + "/api/desk", timeout=5)
    assert exc.value.code == 401

    status, raw = _get(base + "/api/desk", srv.token)
    assert status == 200
    data = json.loads(raw)
    assert set(data) == {
        "now", "mode", "wechat_live", "self_nickname", "inbound_total",
        "pending", "contacts", "wxid", "thread", "draft", "busy",
    }
    assert data["mode"] == "confirm"
    assert data["wxid"] == "wxid_demo_linxia"
    c = data["contacts"][0]
    assert c["label"] == "林夏" and c["initial"] == "林"
    assert c["pending_count"] == 0
    assert "热可可" in c["last_text"]

    # 线程只暴露回复台需要的字段，不泄漏 sort_seq / media_meta_json 等内部列
    assert data["thread"], "线程不能为空"
    assert set(data["thread"][-1]) == {"id", "direction", "content", "msg_type", "created_at", "is_recalled"}
    assert data["thread"][-1]["direction"] == "in"
    assert data["draft"] is None


def test_desk_api_exposes_pending_draft_without_internal_fields(desk_env):
    base, srv, eng = desk_env["base"], desk_env["srv"], desk_env["eng"]
    saved = eng._remember_draft("wxid_demo_linxia", {"replies": ["那家我常去，周末可以一起"], "strategy": "顺着接"})
    assert saved and saved["text"].startswith("那家我常去")

    _, raw = _get(base + "/api/desk?wxid=wxid_demo_linxia", srv.token)
    data = json.loads(raw)
    draft = data["draft"]
    assert draft is not None
    assert draft["draft_id"] == saved["draft_id"]
    assert draft["text"] == "那家我常去，周末可以一起"
    assert draft["kind"] == "reply" and draft["is_proactive"] is False
    # 草稿里的模型原始 source_batch 不属于回复台契约
    assert "source_batch" not in draft and "avoid_replies" not in draft


def test_desk_frontend_static_hygiene():
    html = (STATIC_DIR / "desk.html").read_text(encoding="utf-8")
    js = (STATIC_DIR / "js" / "desk.js").read_text(encoding="utf-8")

    assert html.count("/static/js/desk.js") == 1
    assert "?token=" not in html and "?token=" not in js
    assert "document.body.innerHTML" not in js
    # 请求必须走 X-Twin-Token 头，而不是把 token 拼进 URL
    assert "X-Twin-Token" in js
    # 回复台的核心闭环文案与入口都在
    for phrase in ("告诉 Twin", "确认发送", "换一版", "先不用", "高级控制台", "只在你点"):
        assert phrase in html or phrase in js, f"缺少文案/入口: {phrase}"
