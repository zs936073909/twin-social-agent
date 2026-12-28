"""Twin SQLite 持久化门面（v7）：按领域拆分至 ``twin.storage.*``，保留 100% 向后兼容 API。"""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

from twin.config import DB_FILE, FACTS_FILE
from twin.storage.audit import AuditMixin
from twin.storage.contacts import ContactsMixin
from twin.storage.media_catalog import MediaCatalogMixin
from twin.storage.messages import MessagesMixin
from twin.storage.providers import ProvidersMixin
from twin.storage.schema import init_and_migrate, open_connection, run_with_retry
from twin.storage.secrets import (
    SECRET_FILE,
    SecretDecryptError,
    SecretStorageError,
    decrypt_secret,
    encrypt_secret,
)
from twin.storage.social_os import SocialOSMixin

log = logging.getLogger("twin.store")

__all__ = [
    "SECRET_FILE",
    "SecretDecryptError",
    "SecretStorageError",
    "Store",
    "decrypt_secret",
    "encrypt_secret",
]


class Store(ProvidersMixin, ContactsMixin, MessagesMixin, MediaCatalogMixin, AuditMixin, SocialOSMixin):
    """线程安全且支持跨进程 WAL/busy_timeout 的统一存储门面。"""

    def __init__(self, db_path: Path | None = None, facts_path: Path | None = None):
        self.db_path = Path(db_path or DB_FILE)
        self.facts_path = Path(facts_path or FACTS_FILE)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._seq_gen = int(time.time() * 1000)
        self._conn = open_connection(self.db_path)
        with self._lock:
            init_and_migrate(self._conn)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------------- 全局开关与主人画像 ----------------
    def get_kv(self, k: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
            return str(row["v"]) if row else default

    def set_kv(self, k: str, v: str) -> None:
        def _write() -> None:
            with self._lock:
                self._conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES(?,?)", (k, str(v)))
                self._conn.commit()

        run_with_retry(_write)

    @property
    def auto_enabled(self) -> bool:
        return self.get_kv("auto_enabled", "0") == "1"

    @property
    def mode(self) -> str:
        """两种严格分离的运行模式：confirm=只出草稿等本人确认；auto=自主发送且从不向本人确认。"""
        return "auto" if self.auto_enabled else "confirm"

    @property
    def exit_on_window_close(self) -> bool:
        return self.get_kv("exit_on_window_close", "1") == "1"

    def get_owner_profile(self) -> dict[str, Any]:
        raw = self.get_kv("owner_profile_json", "")
        default = {
            "nickname": "阿泽",
            "occupation": "",
            "city": "",
            "personality": "说话简短直接、爱开点冷幽默玩笑、不油腻不讨好",
            "hobbies": "",
            "schedule": "工作日白天忙正事，午休和晚上较空；凌晨1点后睡",
            "boundaries": "不虚构经历，涉及线下邀约见面或确认关系必须由我本人拍板",
        }
        if not raw:
            return default
        try:
            d = json.loads(raw)
            if isinstance(d, dict):
                default.update(d)
        except (json.JSONDecodeError, TypeError) as exc:
            log.warning("解析 owner_profile_json 失败：%s", exc)
        return default

    def save_owner_profile(self, data: dict[str, Any]) -> dict[str, Any]:
        cur = self.get_owner_profile()
        for k in ("nickname", "occupation", "city", "personality", "hobbies", "schedule", "boundaries"):
            if k in data and data[k] is not None:
                cur[k] = str(data[k]).strip()
        self.set_kv("owner_profile_json", json.dumps(cur, ensure_ascii=False))
        if cur.get("nickname") and cur.get("personality") and (cur.get("occupation") or cur.get("city") or cur.get("hobbies")):
            self.set_kv("persona_submitted", "1")
        return cur

    def get_photo_policy(self) -> dict[str, Any]:
        raw = self.get_kv("photo_policy_json", "")
        default = {
            "allow_on_demand_ai": True,
            "configured": False,
            "food_pref": "家常面食、街边小店简餐、冰美式咖啡",
            "scene_pref": "傍晚下班街角晚霞、绿树步道、雨天车窗",
            "vibe_pref": "手机第一视角随手拍自然光，无滤镜生活烟火气",
        }
        if not raw:
            return default
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                default.update(parsed)
        except (json.JSONDecodeError, TypeError) as exc:
            log.warning("解析 photo_policy_json 失败：%s", exc)
        return default

    def save_photo_policy(self, data: dict[str, Any]) -> dict[str, Any]:
        cur = self.get_photo_policy()
        if "allow_on_demand_ai" in data:
            cur["allow_on_demand_ai"] = bool(data["allow_on_demand_ai"])
        for k in ("food_pref", "scene_pref", "vibe_pref"):
            if k in data and data[k] is not None:
                cur[k] = str(data[k]).strip()
        cur["configured"] = True
        self.set_kv("photo_policy_json", json.dumps(cur, ensure_ascii=False))
        return cur

    def get_readiness(
        self, min_photos: int = 1, require_llm: bool = True, photos: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        prof = self.get_owner_profile()
        submitted = self.get_kv("persona_submitted", "0") == "1"
        persona_ok = bool(
            submitted
            and prof.get("nickname", "").strip()
            and prof.get("personality", "").strip()
            and (prof.get("city", "").strip() or prof.get("occupation", "").strip())
            and prof.get("hobbies", "").strip()
        )
        cat = photos if photos is not None else self.list_real_catalog()
        photo_count = len(cat)
        real_count = sum(1 for p in cat if p.get("source", "real") == "real")
        ai_count = photo_count - real_count
        pp = self.get_photo_policy()
        on_demand_ok = bool(pp.get("configured") and pp.get("allow_on_demand_ai") and (pp.get("food_pref") or pp.get("scene_pref")))
        photos_ok = (real_count >= min_photos) or on_demand_ok

        pool = self.llm_pool_summary()
        llm_ok = (not require_llm) or (pool["healthy_chat"] >= 1)

        missing: list[str] = []
        if require_llm and not llm_ok:
            if pool["enabled_chat"] == 0:
                missing.append("在「模型与中转站」至少接入 1 个对话模型并完成真连通检测")
            elif pool["untested_chat"] > 0 and pool["unhealthy_chat"] == 0:
                missing.append("在「模型与中转站」点击一键真连通检测，确认模型已真正接通")
            else:
                missing.append("当前启用的对话模型均未连通，请更换 Key / 补充备用中转站并通过检测")
        if not persona_ok:
            missing.append("完成「我的人格画像」填写并保存（称呼、城市/职业、性格底色、日常兴趣必填）")
        if not photos_ok:
            missing.append("提交至少 1 张你本人的真实生活照片（逐张标明内容），或保存「聊天即时按需 AI 补图偏好」")
        return {
            "ready": bool(llm_ok and persona_ok and photos_ok),
            "llm_ready": llm_ok,
            "llm_healthy_count": pool["healthy_chat"],
            "llm_enabled_count": pool["enabled_chat"],
            "llm_untested_count": pool["untested_chat"],
            "persona_ready": persona_ok,
            "photos_ready": photos_ok,
            "photo_count": photo_count,
            "real_photo_count": real_count,
            "ai_photo_count": ai_count,
            "on_demand_ai_ready": on_demand_ok,
            "min_photos": min_photos,
            "deficit": 0 if photos_ok else max(0, min_photos - real_count),
            "missing": missing,
        }

    # ---------------- 全局战略分析报告 & Agent 实时热整改指令 ----------------
    def get_global_strategy_report(self) -> dict[str, Any]:
        raw = self.get_kv("global_strategy_json", "")
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except (json.JSONDecodeError, TypeError) as exc:
            log.warning("解析 global_strategy_json 失败：%s", exc)
            return {}

    def save_global_strategy_report(self, report: dict[str, Any]) -> dict[str, Any]:
        rep = dict(report)
        rep["updated_at"] = time.time()
        self.set_kv("global_strategy_json", json.dumps(rep, ensure_ascii=False))
        return rep

    def get_live_tuning(self) -> dict[str, Any]:
        raw = self.get_kv("live_tuning_json", "")
        default: dict[str, Any] = {
            "custom_directives": "",
            "debounce_min": None,
            "debounce_max": None,
            "quiet_start": "",
            "quiet_end": "",
            "max_daily_proactive_global": None,
            "updated_by": "",
            "updated_at": 0,
            "history": [],
        }
        if not raw:
            return default
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                default.update(parsed)
        except (json.JSONDecodeError, TypeError) as exc:
            log.warning("解析 live_tuning_json 失败：%s", exc)
        return default

    def save_live_tuning(self, patch: dict[str, Any], actor: str = "owner", note: str = "") -> dict[str, Any]:
        cur = self.get_live_tuning()
        changes: list[str] = []
        if "custom_directives" in patch and patch["custom_directives"] is not None:
            cur["custom_directives"] = str(patch["custom_directives"]).strip()
            changes.append("全局个性化指令")
        for num_k in ("debounce_min", "debounce_max", "max_daily_proactive_global"):
            if num_k in patch:
                v = patch[num_k]
                cur[num_k] = int(v) if (v is not None and str(v).strip() != "") else None
                changes.append(num_k)
        for str_k in ("quiet_start", "quiet_end"):
            if str_k in patch and patch[str_k] is not None:
                cur[str_k] = str(patch[str_k]).strip()
                changes.append(str_k)
        cur["updated_by"] = actor
        cur["updated_at"] = time.time()
        hist = list(cur.get("history") or [])
        hist.append({
            "ts": time.strftime("%m-%d %H:%M"),
            "actor": actor,
            "note": note or ("更新：" + "、".join(changes) if changes else "实时调优"),
        })
        cur["history"] = hist[-20:]
        self.set_kv("live_tuning_json", json.dumps(cur, ensure_ascii=False))
        return cur

    def proactive_count_today_global(self) -> int:
        day_start = time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1))
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM decisions WHERE trigger_type='proactive' AND status='ok' AND created_at>=?",
                (day_start,),
            ).fetchone()
            return int(row[0]) if row else 0
