"""LLM 供应商渠道池、加密凭据读写与用量统计仓储。"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from typing import Any

from twin.storage.schema import run_with_retry
from twin.storage.secrets import SecretDecryptError, decrypt_secret, encrypt_secret

log = logging.getLogger("twin.storage.providers")


class ProvidersMixin:
    _conn: sqlite3.Connection
    _lock: threading.RLock

    def get_kv(self, k: str, default: str = "") -> str:  # pragma: no cover - provided by Store
        raise NotImplementedError

    def set_kv(self, k: str, v: str) -> None:  # pragma: no cover - provided by Store
        raise NotImplementedError

    @staticmethod
    def _mask_secret(key: str) -> str:
        s = (key or "").strip()
        if not s:
            return ""
        if len(s) <= 8:
            return s[:2] + "****"
        return s[:4] + "****" + s[-4:]

    def get_llm_routing_config(self) -> dict[str, Any]:
        strategy = self.get_kv("llm_routing_strategy", "priority")
        if strategy not in ("priority", "round_robin", "fastest"):
            strategy = "priority"
        return {
            "strategy": strategy,
            "auto_probe_failed": self.get_kv("llm_auto_probe_failed", "1") == "1",
        }

    def save_llm_routing_config(self, data: dict[str, Any]) -> dict[str, Any]:
        st = str(data.get("strategy") or "").strip()
        if st in ("priority", "round_robin", "fastest"):
            self.set_kv("llm_routing_strategy", st)
        if "auto_probe_failed" in data:
            self.set_kv("llm_auto_probe_failed", "1" if data["auto_probe_failed"] else "0")
        return self.get_llm_routing_config()

    def _safe_decrypt(self, stored: str, pid: int | str) -> tuple[str, bool]:
        if not stored:
            return "", False
        try:
            return decrypt_secret(stored), False
        except SecretDecryptError as exc:
            log.error("渠道 id=%s API Key 解密失败：%s", pid, exc)
            return "", True

    def list_llm_providers(self, kind: str | None = None, mask_key: bool = False) -> list[dict[str, Any]]:
        now = time.time()
        with self._lock:
            if kind:
                rows = self._conn.execute(
                    "SELECT * FROM llm_providers WHERE kind=? ORDER BY priority ASC, id ASC", (kind,)
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM llm_providers ORDER BY kind ASC, priority ASC, id ASC"
                ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["enabled"] = bool(d.get("enabled", 1))
            d["json_ok"] = bool(d.get("json_ok", 0))
            cd_rem = max(0, int(float(d.get("cooldown_until") or 0) - now))
            d["cooldown_remaining_s"] = cd_rem
            if d["status"] == "cooldown" and cd_rem == 0:
                d["status"] = "degraded"
            raw_k, dec_err = self._safe_decrypt(str(d.get("api_key") or ""), d.get("id", "?"))
            d["has_api_key"] = bool(raw_k)
            d["secret_error"] = dec_err
            d["api_key_masked"] = "[密文损坏]" if dec_err else self._mask_secret(raw_k)
            if mask_key:
                d.pop("api_key", None)
            else:
                d["api_key"] = raw_k
            out.append(d)
        return out

    def get_llm_provider(self, pid: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM llm_providers WHERE id=?", (int(pid),)).fetchone()
            if not row:
                return None
            d = dict(row)
        d["enabled"] = bool(d.get("enabled", 1))
        d["json_ok"] = bool(d.get("json_ok", 0))
        plain_key, dec_err = self._safe_decrypt(str(d.get("api_key") or ""), d.get("id", pid))
        d["api_key"] = plain_key
        d["has_api_key"] = bool(plain_key)
        d["secret_error"] = dec_err
        d["api_key_masked"] = "[密文损坏]" if dec_err else self._mask_secret(plain_key)
        return d

    def save_llm_provider(self, data: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        pid = data.get("id")
        name = str(data.get("name") or "").strip()
        preset = str(data.get("preset") or "custom").strip()
        kind = "image" if str(data.get("kind") or "chat").strip() == "image" else "chat"
        base_url = str(data.get("base_url") or "").strip().rstrip("/")
        model = str(data.get("model") or "").strip()
        raw_key = str(data.get("api_key") or "").strip()
        enabled = 1 if data.get("enabled", True) else 0
        weight = max(1, min(100, int(data.get("weight") or 1)))
        if not name:
            name = f"{preset} · {model[:24]}" if model else "自定义渠道"

        def _write() -> int:
            with self._lock:
                if pid:
                    existing = self._conn.execute("SELECT * FROM llm_providers WHERE id=?", (int(pid),)).fetchone()
                    if not existing:
                        raise ValueError(f"provider id={pid} not found")
                    existing_stored = str(existing["api_key"] or "")
                    existing_key, _ = self._safe_decrypt(existing_stored, int(pid))
                    keep_existing = not raw_key or "****" in raw_key or raw_key == "[密文损坏]"
                    final_key = existing_key if keep_existing else raw_key
                    prio = int(data["priority"]) if data.get("priority") is not None else int(existing["priority"])
                    changed_conn = (
                        base_url != str(existing["base_url"])
                        or model != str(existing["model"])
                        or (not keep_existing and final_key != existing_key)
                    )
                    if changed_conn:
                        enc_key = existing_stored if keep_existing else encrypt_secret(final_key)
                        self._conn.execute(
                            """UPDATE llm_providers SET
                                name=?, preset=?, kind=?, base_url=?, api_key=?, model=?,
                                priority=?, weight=?, enabled=?, status='untested', json_ok=0,
                                last_error='', cooldown_until=0, consecutive_fails=0, updated_at=?
                               WHERE id=?""",
                            (name, preset, kind, base_url, enc_key, model, prio, weight, enabled, now, int(pid)),
                        )
                    else:
                        self._conn.execute(
                            """UPDATE llm_providers SET
                                name=?, preset=?, kind=?, priority=?, weight=?, enabled=?, updated_at=?
                               WHERE id=?""",
                            (name, preset, kind, prio, weight, enabled, now, int(pid)),
                        )
                    self._conn.commit()
                    return int(pid)
                if data.get("priority") is not None:
                    prio = int(data["priority"])
                else:
                    row = self._conn.execute(
                        "SELECT COALESCE(MAX(priority), 0) FROM llm_providers WHERE kind=?", (kind,)
                    ).fetchone()
                    prio = int(row[0]) + 10
                enc_key = encrypt_secret(raw_key)
                cur = self._conn.execute(
                    """INSERT INTO llm_providers(
                        name, preset, kind, base_url, api_key, model, priority, weight, enabled,
                        status, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?, 'untested', ?, ?)""",
                    (name, preset, kind, base_url, enc_key, model, prio, weight, enabled, now, now),
                )
                self._conn.commit()
                return int(cur.lastrowid or 0)

        saved_id = run_with_retry(_write)
        return self.get_llm_provider(saved_id)  # type: ignore[return-value]

    def record_llm_usage(
        self,
        provider_id: int,
        provider_name: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
    ) -> None:
        def _write() -> None:
            with self._lock:
                self._conn.execute(
                    """INSERT INTO llm_usage(ts, provider_id, provider_name, model, prompt_tokens, completion_tokens)
                       VALUES(?,?,?,?,?,?)""",
                    (
                        time.time(),
                        int(provider_id),
                        str(provider_name),
                        str(model),
                        max(0, int(prompt_tokens)),
                        max(0, int(completion_tokens)),
                    ),
                )
                self._conn.commit()

        run_with_retry(_write)

    def llm_usage_summary(self, days: int = 1) -> dict[str, Any]:
        since = time.time() - max(1, int(days)) * 86400
        with self._lock:
            rows = self._conn.execute(
                """SELECT provider_name, model, COUNT(*) n,
                          SUM(prompt_tokens) p, SUM(completion_tokens) c
                     FROM llm_usage WHERE ts >= ?
                    GROUP BY provider_name, model ORDER BY (p + c) DESC""",
                (since,),
            ).fetchall()
        items = [
            {
                "provider": r["provider_name"],
                "model": r["model"],
                "calls": int(r["n"]),
                "prompt_tokens": int(r["p"] or 0),
                "completion_tokens": int(r["c"] or 0),
                "total_tokens": int((r["p"] or 0) + (r["c"] or 0)),
            }
            for r in rows
        ]
        return {
            "days": days,
            "calls": sum(i["calls"] for i in items),
            "prompt_tokens": sum(i["prompt_tokens"] for i in items),
            "completion_tokens": sum(i["completion_tokens"] for i in items),
            "total_tokens": sum(i["total_tokens"] for i in items),
            "by_channel": items,
        }

    def delete_llm_provider(self, pid: int) -> None:
        def _write() -> None:
            with self._lock:
                self._conn.execute("DELETE FROM llm_providers WHERE id=?", (int(pid),))
                self._conn.commit()

        run_with_retry(_write)

    def batch_save_llm_providers(self, base_data: dict[str, Any], models: list[str]) -> list[dict[str, Any]]:
        base_url = str(base_data.get("base_url") or "").strip().rstrip("/")
        api_key = str(base_data.get("api_key") or "").strip()
        preset = str(base_data.get("preset") or "custom").strip()
        kind = "image" if str(base_data.get("kind") or "chat").strip() == "image" else "chat"
        prefix = str(base_data.get("name_prefix") or base_data.get("name") or preset).strip()
        weight = max(1, min(100, int(base_data.get("weight") or 1)))
        enabled = bool(base_data.get("enabled", True))

        existing_map = {
            (str(p["base_url"]).rstrip("/"), str(p["model"]), str(p["kind"])): p
            for p in self.list_llm_providers(kind=kind, mask_key=False)
        }
        saved: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw_m in models:
            m = str(raw_m or "").strip()
            if not m or m in seen:
                continue
            seen.add(m)
            short_m = m.split("/")[-1][:26]
            ex = existing_map.get((base_url, m, kind))
            payload = {
                "id": ex["id"] if ex else None,
                "name": ex["name"] if ex else f"{prefix} · {short_m}",
                "preset": preset,
                "kind": kind,
                "base_url": base_url,
                "api_key": api_key,
                "model": m,
                "weight": weight,
                "enabled": enabled,
            }
            saved.append(self.save_llm_provider(payload))
        return saved

    def reorder_llm_providers(self, ordered_ids: list[int]) -> None:
        now = time.time()

        def _write() -> None:
            with self._lock:
                for idx, pid in enumerate(ordered_ids, start=1):
                    self._conn.execute(
                        "UPDATE llm_providers SET priority=?, updated_at=? WHERE id=?",
                        (idx * 10, now, int(pid)),
                    )
                self._conn.commit()

        run_with_retry(_write)

    def record_provider_probe(
        self,
        pid: int,
        ok: bool,
        status: str,
        latency_ms: int,
        error: str = "",
        json_ok: bool = False,
        cooldown_seconds: float = 0.0,
    ) -> None:
        now = time.time()
        cd_until = (now + cooldown_seconds) if (not ok and cooldown_seconds > 0) else 0.0

        def _write() -> None:
            with self._lock:
                if ok:
                    self._conn.execute(
                        """UPDATE llm_providers SET
                            status=?, json_ok=?, last_latency_ms=?, last_error='',
                            last_checked_at=?, cooldown_until=0, consecutive_fails=0, updated_at=?
                           WHERE id=?""",
                        (status, 1 if json_ok else 0, int(latency_ms), now, now, int(pid)),
                    )
                else:
                    self._conn.execute(
                        """UPDATE llm_providers SET
                            status=?, json_ok=0, last_latency_ms=?, last_error=?,
                            last_checked_at=?, cooldown_until=?, consecutive_fails=consecutive_fails+1, updated_at=?
                           WHERE id=?""",
                        (status, int(latency_ms), str(error)[:240], now, cd_until, now, int(pid)),
                    )
                self._conn.commit()

        run_with_retry(_write)

    def record_provider_call_result(
        self,
        pid: int,
        ok: bool,
        latency_ms: int,
        error: str = "",
        cooldown_seconds: float = 0.0,
        status: str = "",
        json_ok: bool = True,
    ) -> None:
        now = time.time()

        def _write() -> None:
            with self._lock:
                if ok:
                    self._conn.execute(
                        """UPDATE llm_providers SET
                            status='healthy', json_ok=?, last_latency_ms=?, last_error='',
                            last_checked_at=?, cooldown_until=0, consecutive_fails=0,
                            success_count=success_count+1, updated_at=?
                           WHERE id=?""",
                        (1 if json_ok else 0, int(latency_ms), now, now, int(pid)),
                    )
                else:
                    st = status or ("cooldown" if cooldown_seconds > 0 else "unhealthy")
                    cd_until = (now + cooldown_seconds) if cooldown_seconds > 0 else 0.0
                    self._conn.execute(
                        """UPDATE llm_providers SET
                            status=?, last_latency_ms=?, last_error=?, last_checked_at=?,
                            cooldown_until=?, consecutive_fails=consecutive_fails+1,
                            fail_count=fail_count+1, updated_at=?
                           WHERE id=?""",
                        (st, int(latency_ms), str(error)[:240], now, cd_until, now, int(pid)),
                    )
                self._conn.commit()

        run_with_retry(_write)

    def seed_default_providers_from_config(self, cfg) -> int:
        with self._lock:
            cnt = int(self._conn.execute("SELECT COUNT(*) FROM llm_providers").fetchone()[0])
            if cnt > 0:
                return 0
        api_key = getattr(cfg, "api_key", "") or ""
        base_url = str(cfg.get("llm", "base_url", "https://api-inference.modelscope.cn/v1")).rstrip("/")
        primary = str(cfg.get("llm", "model", "Qwen/Qwen3.8-Flash-Next")).strip()
        fallbacks = list(cfg.get("llm", "fallback_models", []))
        preset = "modelscope" if "modelscope.cn" in base_url else "custom"
        created = 0
        if primary:
            self.save_llm_provider({
                "name": f"默认主模型 · {primary.split('/')[-1]}",
                "preset": preset,
                "kind": "chat",
                "base_url": base_url,
                "api_key": api_key,
                "model": primary,
                "priority": 10,
                "enabled": bool(api_key),
            })
            created += 1
        prio = 20
        for fb in fallbacks:
            fb = str(fb or "").strip()
            if not fb or fb == primary:
                continue
            auto_en = bool(api_key) and not ("modelscope.cn" in base_url and fb.startswith("ZhipuAI/"))
            self.save_llm_provider({
                "name": f"备用模型 · {fb.split('/')[-1]}",
                "preset": preset,
                "kind": "chat",
                "base_url": base_url,
                "api_key": api_key,
                "model": fb,
                "priority": prio,
                "enabled": auto_en,
            })
            prio += 10
            created += 1
        img_model = str(cfg.get("image", "model", "Qwen/Qwen-Image")).strip()
        if img_model:
            self.save_llm_provider({
                "name": f"即时生图 · {img_model.split('/')[-1]}",
                "preset": preset,
                "kind": "image",
                "base_url": base_url,
                "api_key": api_key,
                "model": img_model,
                "priority": 10,
                "enabled": bool(api_key),
            })
            created += 1
        return created

    def llm_pool_summary(self) -> dict[str, Any]:
        chats = self.list_llm_providers(kind="chat", mask_key=True)
        imgs = self.list_llm_providers(kind="image", mask_key=True)
        en_chat = [p for p in chats if p["enabled"]]
        healthy = [p for p in en_chat if p["status"] in ("healthy", "degraded") and p["cooldown_remaining_s"] == 0]
        cooldown = [p for p in en_chat if p["cooldown_remaining_s"] > 0]
        untested = [p for p in en_chat if p["status"] == "untested"]
        unhealthy = [p for p in en_chat if p["status"] == "unhealthy"]
        primary = healthy[0] if healthy else (en_chat[0] if en_chat else None)
        return {
            "total_chat": len(chats),
            "enabled_chat": len(en_chat),
            "healthy_chat": len(healthy),
            "cooldown_chat": len(cooldown),
            "untested_chat": len(untested),
            "unhealthy_chat": len(unhealthy),
            "enabled_image": sum(1 for p in imgs if p["enabled"]),
            "primary_name": primary["name"] if primary else "",
            "primary_latency_ms": primary["last_latency_ms"] if primary else 0,
            "routing": self.get_llm_routing_config(),
        }
