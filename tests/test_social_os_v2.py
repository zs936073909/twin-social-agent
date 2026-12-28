"""Twin v2 Personal Social OS 离线单元与 HTTP API 集成测试。"""
from __future__ import annotations

import json
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from twin.config import Config
from twin.engine import TwinEngine
from twin.panel import PanelServer
from twin.social_os import (
    apply_drop,
    build_energy_ledger,
    build_morning_brief,
    build_social_orbit,
    chat_advisor,
    compute_tone_mirror,
    detect_platform_from_url,
    generate_tone_variants,
    ingest_drop,
    recommend_ammo_for_contact,
)
from twin.store import Store
from twin.transport import FakeTransport


def _seed_store(td_p: Path) -> Store:
    store = Store(db_path=td_p / "v2.sqlite3", facts_path=td_p / "facts.md")
    store.upsert_whitelist_contact("wxid_linxia", "林夏", nickname="夏夏", relation_type="dating")
    store.upsert_whitelist_contact("wxid_laozhou", "老周", nickname="老周", relation_type="friend")
    store.upsert_whitelist_contact("wxid_boss", "王总", nickname="王总", relation_type="work")
    store.update_contact_dossier("wxid_linxia", {
        "heat_score": 82,
        "preferences": ["冷萃咖啡", "猫"],
        "open_loops": [{"event": "考科二", "due_date": time.strftime("%Y-%m-%d"), "hook": "问考试结果"}],
    })
    store.update_contact_dossier("wxid_laozhou", {"heat_score": 55})
    store.update_contact_dossier("wxid_boss", {"heat_score": 30})
    now = time.time()
    # 林夏：高互动、短句幽默
    for i in range(4):
        store.record_message("wxid_linxia", "in", f"哈哈今天好开心{i}！", created_at=now - 3600 + i * 10)
        store.record_message("wxid_linxia", "out_owner", f"哈哈你这波可以{i}", created_at=now - 3500 + i * 10)
    # 王总：焦虑长回复 + 静默超 14 天 + 未回主动
    store.record_message("wxid_boss", "in", "收到", created_at=now - 20 * 86400)
    store.record_message("wxid_boss", "out_owner", "王总您好关于下周项目排期我这边已经整理好完整对比表和风险点随时可以发您过目", created_at=now - 19 * 86400)
    with store._lock:
        store._conn.execute(
            "UPDATE contacts SET unanswered_proactive=2, last_inbound_at=?, last_outbound_at=? WHERE wxid='wxid_boss'",
            (now - 20 * 86400, now - 19 * 86400),
        )
        store._conn.commit()
    return store


def test_detect_platform_and_drop_apply() -> None:
    assert detect_platform_from_url("https://v.douyin.com/abc/") == "douyin"
    assert detect_platform_from_url("https://www.xiaohongshu.com/explore/123") == "xiaohongshu"
    assert detect_platform_from_url("https://b23.tv/xyz") == "bilibili"
    assert detect_platform_from_url("https://mp.weixin.qq.com/s/1") == "wechat"
    assert detect_platform_from_url("https://qzone.qq.com/1") == "qq"
    assert detect_platform_from_url("https://example.com") == "note"

    with tempfile.TemporaryDirectory() as td:
        store = _seed_store(Path(td))
        try:
            res = ingest_drop(
                store,
                None,
                "林夏最近喜欢手冲咖啡 https://v.douyin.com/abc123；她下周四考科二，千万别告诉老周她也在准备换工作",
                use_llm=False,
            )
            assert res["ok"] is True and res["used_llm"] is False
            drop = res["drop"]
            assert drop["source_scene"] == "douyin"
            assert drop["extracted_url"] == "https://v.douyin.com/abc123"
            assert drop["wxid"] == "wxid_linxia"
            assert any("手冲咖啡" in f for f in drop["parsed_facts"])
            assert any("考科二" in lp["event"] for lp in drop["parsed_loops"])
            assert any(r["do_not_leak"] and r["dst_wxid"] == "wxid_laozhou" for r in drop["parsed_relations"])

            ap = apply_drop(store, drop["id"], save_as_ammo=True, ammo_vibe="aesthetic")
            assert ap["ok"] is True and ap["drop"]["status"] == "applied"
            assert ap["applied"]["facts"] >= 1
            assert ap["applied"]["relations"] == 1
            assert ap["applied"]["ammo"] == 1
            c = store.get_contact("wxid_linxia")
            assert c is not None and any("手冲咖啡" in p for p in c["preferences"])
            rels = store.list_person_relations("wxid_linxia")
            assert len(rels) == 1 and rels[0]["do_not_leak"] is True
        finally:
            store.close()


def test_relations_symmetric_dedup_and_ammo_recommend() -> None:
    with tempfile.TemporaryDirectory() as td:
        store = _seed_store(Path(td))
        try:
            r1 = store.save_person_relation(src_wxid="wxid_laozhou", dst_wxid="wxid_linxia", relation_kind="mutual_friend", note="大学同学")
            r2 = store.save_person_relation(src_wxid="wxid_linxia", dst_wxid="wxid_laozhou", relation_kind="mutual_friend", note="同班同学")
            assert r1["id"] == r2["id"]
            assert r2["note"] == "同班同学"

            a1 = store.add_ammo_item(title="杭州冷萃咖啡隐藏店", url="https://xhslink.com/a", source_platform="xiaohongshu", tags=["冷萃咖啡", "探店"], vibe="aesthetic")
            a2 = store.add_ammo_item(title="年度财报分析", source_platform="wechat", tags=["财务"], vibe="insight")
            recs = recommend_ammo_for_contact(store, "wxid_linxia", limit=3)
            assert len(recs) == 2 and recs[0]["id"] == a1["id"] and recs[0]["score"] > recs[1]["score"]

            store.mark_ammo_used(a1["id"], "wxid_linxia", caption="发你")
            recs_after = recommend_ammo_for_contact(store, "wxid_linxia", limit=3)
            assert all(x["id"] != a1["id"] for x in recs_after)
            assert recs_after[0]["id"] == a2["id"]
        finally:
            store.close()


def test_tone_mirror_variants_orbit_brief_ledger_and_purge() -> None:
    with tempfile.TemporaryDirectory() as td:
        store = _seed_store(Path(td))
        try:
            store.save_person_relation(src_wxid="wxid_linxia", dst_wxid="wxid_laozhou", relation_kind="do_not_leak", note="别提换工作", do_not_leak=True)
            store.record_tone_edit(wxid="wxid_linxia", style_tier="restrained", original_draft="你今天是不是特别特别累呀记得早点休息", final_text="今天够折腾先歇着")
            mirror = compute_tone_mirror(store, "wxid_linxia")
            assert mirror["tone_edits_count"] == 1
            assert mirror["preferred_tier"] == "restrained"
            assert mirror["avg_edit_len_delta"] < 0

            variants = generate_tone_variants(store, None, "wxid_linxia", "今天加班好累")
            assert set(variants["variants"].keys()) == {"restrained", "playful", "warm"}
            assert any("老周" in w for w in variants["do_not_leak_warnings"])

            brief = build_morning_brief(store)
            assert brief["counts"]["due_loops"] >= 1
            assert brief["counts"]["quiet"] >= 1

            orbit = build_social_orbit(store)
            assert orbit["summary"]["total_nodes"] == 3
            assert orbit["summary"]["leak_wall_count"] == 1
            lin_node = next(n for n in orbit["nodes"] if n["wxid"] == "wxid_linxia")
            assert lin_node["ring"] == "inner"

            ledger = build_energy_ledger(store)
            assert any(bs["kind"] == "anxious_long" and bs["wxid"] == "wxid_boss" for bs in ledger["blind_spots"])
            assert any(bs["kind"] == "chase" and bs["wxid"] == "wxid_boss" for bs in ledger["blind_spots"])

            adv_brief = chat_advisor(store, None, "今天先推进谁")
            assert adv_brief["ok"] is True and adv_brief["used_llm"] is False
            adv_leak = chat_advisor(store, None, "检查防漏嘴红线", wxid="wxid_linxia")
            assert any("老周" in w for w in adv_leak["do_not_leak_warnings"])

            # purge_contact 应彻底清理全部 Social OS v2 表
            ingest_drop(store, None, "林夏喜欢冰美式", wxid="wxid_linxia", use_llm=False)
            ammo = store.add_ammo_item(title="测试弹药", source_platform="note")
            store.mark_ammo_used(ammo["id"], "wxid_linxia")
            counts = store.purge_contact("wxid_linxia")
            assert counts["social_drops"] >= 1
            assert counts["ammo_usage"] >= 1
            assert counts["person_relations"] >= 1
            assert counts["tone_edits"] >= 1
        finally:
            store.close()


def test_panel_social_os_http_endpoints() -> None:
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        store = _seed_store(td_p)
        engine = TwinEngine(Config(raw={"llm": {"model": ""}, "image": {"model": ""}}, contacts=[]), store, FakeTransport())
        srv = PanelServer(engine)
        srv.port = 18791
        url = srv.start(open_app_window=False)
        try:
            # 无 token 必须 401
            try:
                urllib.request.urlopen(url + "/api/social_os/overview", timeout=5)
                raise AssertionError("Expected 401 without token")
            except urllib.error.HTTPError as e:
                assert e.code == 401

            headers = {"X-Twin-Token": srv.token, "Content-Type": "application/json"}
            req_ov = urllib.request.Request(url + "/api/social_os/overview", headers=headers)
            ov = json.loads(urllib.request.urlopen(req_ov, timeout=5).read().decode())
            assert ov["ok"] is True and ov["orbit"]["summary"]["total_nodes"] == 3

            def _post(path: str, payload: dict) -> dict:
                req = urllib.request.Request(url + path, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
                return json.loads(urllib.request.urlopen(req, timeout=5).read().decode())

            d_res = _post("/api/social_os/drop", {"raw_text": "小红书看到林夏喜欢的咖啡 https://xhslink.com/demo", "use_llm": False})
            assert d_res["ok"] is True and d_res["drop"]["source_scene"] == "xiaohongshu"

            a_res = _post("/api/social_os/ammo/save", {"title": "手冲咖啡指南", "url": "https://b23.tv/x", "tags": "咖啡,手冲", "vibe": "insight"})
            assert a_res["ok"] is True and a_res["item"]["source_platform"] == "bilibili"

            adv = _post("/api/social_os/advisor/chat", {"message": "帮我复盘能量账本", "wxid": "wxid_linxia"})
            assert adv["ok"] is True and "能量" in adv["reply"]

            v_res = _post("/api/social_os/tone/variants", {"wxid": "wxid_linxia", "message": "周末去哪玩"})
            assert v_res["ok"] is True and "playful" in v_res["variants"]
        finally:
            srv.stop()
            store.close()
