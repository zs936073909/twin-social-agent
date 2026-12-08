"""中转站级多供应商 LLM 路由器 v5：
- 多供应商/多中转站渠道池（魔搭/DeepSeek/硅基流动/OpenRouter/通义/智谱/Kimi/火山方舟/Ollama/任意 New API & One API）
- 三种路由策略：优先级顺次兜底 (priority) | 轮询分摊 (round_robin) | 最低延迟优先 (fastest)
- 按 HTTP 状态码分级熔断冷却：401/403/402/404 长熔断并立刻切换；429 指数短冷却；5xx/断连双栈快试后短冷却
- 两段式真连通探活：自动拉取 /models 列表 + 极低成本真实对话 & JSON 能力探针（杜绝假 200）
- 零浪费半开自愈：仅对故障/冷却到期渠道做自适应退避恢复探测，不对健康渠道刷钱
"""
from __future__ import annotations

import concurrent.futures
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from typing import Any

from openai import OpenAI

log = logging.getLogger("twin.llm")

USER_AGENT = "Twin-RelayClient/5.0"

PROVIDER_PRESETS: list[dict[str, Any]] = [
    {
        "id": "modelscope",
        "label": "魔搭社区 ModelScope",
        "base_url": "https://api-inference.modelscope.cn/v1",
        "default_model": "Qwen/Qwen3.8-Flash-Next",
        "default_image_model": "Qwen/Qwen-Image",
        "key_optional": False,
        "hint": "国内免费推理额度多，填 ms-xxx Token；对话与 Qwen-Image 生图通用",
    },
    {
        "id": "deepseek",
        "label": "DeepSeek 官方",
        "base_url": "https://api.deepseek.com/v1",
        "default_model": "deepseek-chat",
        "default_image_model": "",
        "key_optional": False,
        "hint": "中文口语自然、性价比高，推荐作为主力或高优先级备用",
    },
    {
        "id": "siliconflow",
        "label": "硅基流动 SiliconFlow",
        "base_url": "https://api.siliconflow.cn/v1",
        "default_model": "Qwen/Qwen2.5-72B-Instruct",
        "default_image_model": "black-forest-labs/FLUX.1-schnell",
        "key_optional": False,
        "hint": "国内高速聚合，同时支持对话与 FLUX 同步生图",
    },
    {
        "id": "openrouter",
        "label": "OpenRouter 聚合",
        "base_url": "https://openrouter.ai/api/v1",
        "default_model": "deepseek/deepseek-chat-v3-0324",
        "default_image_model": "",
        "key_optional": False,
        "hint": "海外全模型一站式聚合（支持免费模型与 Claude/GPT/Gemini）",
    },
    {
        "id": "dashscope",
        "label": "阿里云百炼 / 通义",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "default_model": "qwen-plus",
        "default_image_model": "",
        "key_optional": False,
        "hint": "阿里云 OpenAI 兼容模式，稳定低延迟",
    },
    {
        "id": "zhipu",
        "label": "智谱清言 BigModel",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "default_model": "glm-4-flash",
        "default_image_model": "cogview-3-flash",
        "key_optional": False,
        "hint": "GLM-4-Flash 免费/超低价，适合作为高可用兜底通道",
    },
    {
        "id": "moonshot",
        "label": "月之暗面 Kimi",
        "base_url": "https://api.moonshot.cn/v1",
        "default_model": "moonshot-v1-8k",
        "default_image_model": "",
        "key_optional": False,
        "hint": "中文细腻度好，标准 OpenAI 协议",
    },
    {
        "id": "volcengine",
        "label": "火山引擎方舟 (豆包)",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "default_model": "doubao-1-5-pro-32k-250115",
        "default_image_model": "",
        "key_optional": False,
        "hint": "填推理接入点 ID (ep-xxx) 或模型 ID",
    },
    {
        "id": "openai",
        "label": "OpenAI 官方",
        "base_url": "https://api.openai.com/v1",
        "default_model": "gpt-4o-mini",
        "default_image_model": "gpt-image-1",
        "key_optional": False,
        "hint": "官方接口，需网络环境可达",
    },
    {
        "id": "ollama",
        "label": "本地 Ollama / LM Studio",
        "base_url": "http://127.0.0.1:11434/v1",
        "default_model": "qwen2.5:14b",
        "default_image_model": "",
        "key_optional": True,
        "hint": "本地局域网推理，无需 API Key，零费用隐私极佳",
    },
    {
        "id": "custom",
        "label": "自定义中转站 (New API / One API)",
        "base_url": "https://your-relay.com/v1",
        "default_model": "",
        "default_image_model": "",
        "key_optional": False,
        "hint": "任意兼容 OpenAI 协议的个人/商用中转站，填域名或 /v1 均自动适配",
    },
]


class LLMExhaustedError(RuntimeError):
    """渠道池中全部候选模型均调用失败，需转交本人接管。"""


def normalize_base_url(url: str) -> str:
    """自动纠错用户随手粘贴的中转站地址（如忘了 /v1 或多粘了 /chat/completions）。"""
    u = (url or "").strip().rstrip("/")
    if not u:
        return ""
    if not re.match(r"^https?://", u, re.I):
        u = "https://" + u
    for suffix in ("/chat/completions", "/completions", "/images/generations", "/models"):
        if u.lower().endswith(suffix):
            u = u[: -len(suffix)].rstrip("/")
    # 如果只有域名没有路径段（例如 https://relay.xxx.com），自动补 /v1
    m = re.match(r"^(https?://[^/]+)(.*)$", u, re.I)
    if m and (not m.group(2) or m.group(2) == "/"):
        u = m.group(1) + "/v1"
    return u


def extract_json_object(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if "</think>" in text:
        text = text.split("</think>", 1)[1].strip()
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    if m:
        text = m.group(1).strip()
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        cand = re.sub(r",\s*([}\]])", r"\1", text[start : end + 1])
        obj = json.loads(cand)
        if isinstance(obj, dict):
            return obj
    raise ValueError(f"无法从模型输出解析 JSON: {text[:240]}")


def _extract_http_code(err: Exception | str) -> int | None:
    if isinstance(err, urllib.error.HTTPError):
        return int(err.code)
    code = getattr(err, "status_code", None)
    if isinstance(code, int):
        return code
    s = str(err)
    m = re.search(r"\b(400|401|402|403|404|408|429|500|502|503|504)\b", s)
    return int(m.group(1)) if m else None


def classify_error(err: Exception | str, consecutive_fails: int = 0, retry_after: float | None = None) -> tuple[str, float, str, bool]:
    """分级熔断错误分类器。
    返回: (status, cooldown_seconds, human_diagnosis, retry_same_channel_once)
    """
    code = _extract_http_code(err)
    s = str(err or "")
    sl = s.lower()

    if "<html" in sl or "<!doctype html" in sl:
        return ("unhealthy", 1800.0, "返回了网页 HTML 而非 API JSON，请检查中转站 Base URL 是否正确", False)

    if code in (401, 403) or "invalid_api_key" in sl or "unauthorized" in sl or "authentication" in sl or "not bound" in sl:
        return ("unhealthy", 1800.0, f"{code or 401} Key 无效、已过期或账号未绑定该模型权限", False)

    if code == 402 or "insufficient_quota" in sl or "insufficient balance" in sl or "余额不足" in s or "quota exceeded" in sl or "credit" in sl and "exhaust" in sl:
        return ("unhealthy", 1800.0, f"{code or 402} 账户余额或免费额度已耗尽", False)

    if code == 404 or "model_not_found" in sl or "does not exist" in sl or "no available channel" in sl or "无可用渠道" in s:
        return ("unhealthy", 1800.0, f"{code or 404} 模型 ID 不存在、已下架或中转站接口路径不对", False)

    if code == 429 or "rate limit" in sl or "too many requests" in sl or "限流" in s:
        cd = float(retry_after) if (retry_after and retry_after > 0) else min(600.0, 60.0 * (2 ** min(consecutive_fails, 3)))
        return ("cooldown", cd, f"429 触发限流/并发上限，已自动冷却 {int(cd)}s 并切备用渠道", False)

    if code == 400 or "content_filter" in sl or "content policy" in sl or "敏感" in s:
        return ("degraded", 20.0, f"400 参数不兼容或触发风控 ({s[:80]})，切换异构备用模型", False)

    if code in (500, 502, 503, 504, 408) or any(w in sl for w in ("timeout", "timed out", "connection", "eof", "reset", "getaddrinfo", "ssl", "refused")):
        return ("cooldown", 45.0, f"网络超时或上游瞬时故障 ({s[:90]})，已短冷却 45s", True)

    if "解析 json" in sl or "空内容" in s or "empty" in sl:
        return ("cooldown", 30.0, f"模型返回格式异常 ({s[:80]})，已切换备用渠道", False)

    return ("cooldown", 45.0, f"上游调用失败: {s[:110]}", True)


def _read_http_error_body(e: urllib.error.HTTPError) -> str:
    try:
        raw = e.read().decode("utf-8", errors="replace")
        return f"HTTP {e.code}: {raw[:220]}"
    except Exception:
        return f"HTTP {e.code}: {e.reason}"


def fetch_remote_models(base_url: str, api_key: str, timeout: float = 12.0) -> dict[str, Any]:
    """第 1 段探测：调用中转站 /models 拉取可用模型清单（不计入真连上，仅辅助选模型）。"""
    norm = normalize_base_url(base_url)
    if not norm:
        return {"ok": False, "models": [], "error": "请先填写 Base URL"}
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json", "Connection": "close"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key.strip()}"

    t0 = time.time()
    try:
        req = urllib.request.Request(f"{norm}/models", headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        ms = int((time.time() - t0) * 1000)
        if "<html" in raw[:300].lower():
            return {"ok": False, "models": [], "latency_ms": ms, "error": "该地址返回网页 HTML，不是 OpenAI 兼容 API"}
        obj = json.loads(raw)
        items = obj.get("data") if isinstance(obj, dict) else (obj if isinstance(obj, list) else [])
        models = sorted({
            str(x.get("id") or x.get("model") or x)
            for x in (items or [])
            if (isinstance(x, dict) and (x.get("id") or x.get("model"))) or (isinstance(x, str) and x.strip())
        })
        return {"ok": True, "models": models, "count": len(models), "latency_ms": ms, "normalized_url": norm}
    except urllib.error.HTTPError as e:
        ms = int((time.time() - t0) * 1000)
        body = _read_http_error_body(e)
        _, _, diag, _ = classify_error(body)
        return {"ok": False, "models": [], "latency_ms": ms, "error": f"拉取模型列表失败：{diag}（部分中转站会关闭 /models，仍可手填模型 ID 后点真连通检测）", "normalized_url": norm}
    except Exception as e:
        ms = int((time.time() - t0) * 1000)
        return {"ok": False, "models": [], "latency_ms": ms, "error": f"连接失败：{str(e)[:120]}", "normalized_url": norm}


class LLMClient:
    """支持多供应商/中转站故障切换、熔断冷却与真连通探活的统一模型路由器。"""

    def __init__(self, cfg, store=None):
        self.cfg = cfg
        self.store = store
        self.timeout = float(cfg.get("llm", "timeout", 110))
        self.max_tokens = int(cfg.get("llm", "max_tokens", 4096))
        self.temperature = float(cfg.get("llm", "temperature", 0.72))
        self._rr_lock = threading.Lock()
        self._rr_cursor = 0
        self._last_bg_probe = 0.0
        if self.store is not None:
            self.store.seed_default_providers_from_config(cfg)

    def _urllib_chat_once(
        self,
        base_url: str,
        api_key: str,
        model: str,
        messages: list[dict],
        max_tokens: int,
        temperature: float,
        timeout: float,
    ) -> tuple[str, dict[str, Any]]:
        norm = normalize_base_url(base_url)
        payload = json.dumps({
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": False,
        }).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            "Connection": "close",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key.strip()}"
        req = urllib.request.Request(f"{norm}/chat/completions", data=payload, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_body = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            raise RuntimeError(_read_http_error_body(e)) from e

        if "<html" in raw_body[:300].lower() or "<!doctype" in raw_body[:300].lower():
            raise RuntimeError("返回了 HTML 网页而非 JSON 响应 (<html)")
        data = json.loads(raw_body)
        if isinstance(data, dict) and data.get("error"):
            err_obj = data["error"]
            msg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
            raise RuntimeError(f"上游返回业务错误: {msg}")
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError("上游返回空内容 (choices 为空)")
        msg = choices[0].get("message") or {}
        content = str(msg.get("content") or "").strip()
        if not content and msg.get("reasoning_content"):
            content = str(msg.get("reasoning_content") or "").strip()
        if not content:
            raise RuntimeError("上游返回空内容 (content 为空)")
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        return content, usage

    def _openai_stream_once(
        self,
        base_url: str,
        api_key: str,
        model: str,
        messages: list[dict],
        max_tokens: int,
        temperature: float,
        timeout: float,
    ) -> tuple[str, dict[str, Any]]:
        norm = normalize_base_url(base_url)
        client = OpenAI(
            base_url=norm,
            api_key=(api_key or "ollama-local").strip(),
            timeout=timeout,
            max_retries=0,
            default_headers={"User-Agent": USER_AGENT},
        )
        stream = client.chat.completions.create(
            model=model,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
            stream=True,
            stream_options={"include_usage": True},
        )
        parts: list[str] = []
        usage: dict[str, Any] = {}
        for chunk in stream:
            if getattr(chunk, "usage", None):
                u = chunk.usage
                usage = {
                    "prompt_tokens": getattr(u, "prompt_tokens", 0) or 0,
                    "completion_tokens": getattr(u, "completion_tokens", 0) or 0,
                    "total_tokens": getattr(u, "total_tokens", 0) or 0,
                }
            if chunk.choices:
                c = getattr(chunk.choices[0].delta, "content", None)
                if c:
                    parts.append(c)
        raw = "".join(parts).strip()
        if not raw:
            raise RuntimeError("流式返回空内容")
        return raw, usage

    # ---------------- 两段式真连通探活（杜绝假 200） ----------------
    def probe_provider(self, provider: dict[str, Any], persist: bool = True, timeout: float = 22.0) -> dict[str, Any]:
        """对单条渠道发起真实连通检测：
        - chat 渠道：发极短真实对话探针，校验 网络+鉴权+余额+模型存在+非HTML+JSON遵循+实测延迟；
        - image 渠道：校验 /models 鉴权与接口可达（不浪费生图费用）。
        """
        pid = provider.get("id")
        kind = str(provider.get("kind") or "chat")
        base_url = normalize_base_url(str(provider.get("base_url") or ""))
        api_key = str(provider.get("api_key") or "").strip()
        model = str(provider.get("model") or "").strip()
        preset = str(provider.get("preset") or "custom")

        if not base_url or not model:
            res = {"ok": False, "status": "unhealthy", "latency_ms": 0, "json_ok": False, "error": "Base URL 或模型 ID 为空"}
            if persist and pid and self.store:
                self.store.record_provider_probe(int(pid), False, "unhealthy", 0, res["error"], False, 1800.0)
            return res

        if not api_key and preset != "ollama" and "127.0.0.1" not in base_url and "localhost" not in base_url:
            res = {"ok": False, "status": "unhealthy", "latency_ms": 0, "json_ok": False, "error": "未填写 API Key"}
            if persist and pid and self.store:
                self.store.record_provider_probe(int(pid), False, "unhealthy", 0, res["error"], False, 1800.0)
            return res

        t0 = time.time()
        if kind == "image":
            m_res = fetch_remote_models(base_url, api_key, timeout=min(12.0, timeout))
            ms = m_res.get("latency_ms", int((time.time() - t0) * 1000))
            if m_res.get("ok"):
                found = (not m_res["models"]) or (model in m_res["models"])
                note = "生图接口鉴权通过，模型已就绪" if found else f"生图接口鉴权通过（/models 未列出 {model}，生图时按实测校验）"
                if persist and pid and self.store:
                    self.store.record_provider_probe(int(pid), True, "healthy", ms, "", True, 0.0)
                return {"ok": True, "status": "healthy", "latency_ms": ms, "json_ok": True, "message": note, "normalized_url": base_url}
            # 如果 /models 返回 401/402/403 明确失败；若仅 /models 404（某些中转站禁用 /models），视作可尝试
            err_txt = str(m_res.get("error") or "探测失败")
            if any(k in err_txt for k in ("401", "403", "402", "HTML", "连接失败")):
                if persist and pid and self.store:
                    self.store.record_provider_probe(int(pid), False, "unhealthy", ms, err_txt, False, 1800.0)
                return {"ok": False, "status": "unhealthy", "latency_ms": ms, "json_ok": False, "error": err_txt, "normalized_url": base_url}
            if persist and pid and self.store:
                self.store.record_provider_probe(int(pid), True, "degraded", ms, "", True, 0.0)
            return {"ok": True, "status": "degraded", "latency_ms": ms, "json_ok": True, "message": "中转站未开放 /models 列表，生图时按实测生效", "normalized_url": base_url}

        # chat 渠道：真实极低成本对话探针
        probe_msgs = [
            {"role": "system", "content": 'You are a connectivity probe. Reply ONLY with valid JSON: {"ok":true}'},
            {"role": "user", "content": 'ping'},
        ]
        try:
            reply, _probe_usage = self._urllib_chat_once(
                base_url=base_url,
                api_key=api_key,
                model=model,
                messages=probe_msgs,
                max_tokens=32,
                temperature=0.0,
                timeout=timeout,
            )
            ms = int((time.time() - t0) * 1000)
            json_ok = False
            try:
                obj = extract_json_object(reply)
                json_ok = isinstance(obj, dict)
            except Exception:
                json_ok = False
            status = "healthy" if json_ok else "degraded"
            msg = (
                f"已真连上 · {ms}ms · 支持 JSON 结构输出"
                if json_ok
                else f"已真连上 · {ms}ms · 回复偏自由文本（JSON 遵循稍弱，建议配备用）"
            )
            if persist and pid and self.store:
                self.store.record_provider_probe(int(pid), True, status, ms, "", json_ok, 0.0)
            return {
                "ok": True,
                "status": status,
                "latency_ms": ms,
                "json_ok": json_ok,
                "sample": reply[:80],
                "message": msg,
                "normalized_url": base_url,
            }
        except Exception as e:
            ms = int((time.time() - t0) * 1000)
            st, cd, diag, _ = classify_error(e, consecutive_fails=int(provider.get("consecutive_fails") or 0))
            if persist and pid and self.store:
                self.store.record_provider_probe(int(pid), False, st, ms, diag, False, cd)
            return {
                "ok": False,
                "status": st,
                "latency_ms": ms,
                "json_ok": False,
                "error": diag,
                "raw_error": str(e)[:180],
                "normalized_url": base_url,
            }

    def _probe_batch_paced(self, targets: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """按主机域名分组错峰探活：不同中转站全并发，同域名多模型顺序+微间隔，防单 Token 并发触发 TLS EOF。"""
        if not targets:
            return []
        by_host: dict[str, list[dict[str, Any]]] = {}
        for p in targets:
            host = normalize_base_url(str(p.get("base_url") or "")).split("/")[2] if "://" in str(p.get("base_url") or "") else "default"
            by_host.setdefault(host, []).append(p)

        def _probe_host_group(group: list[dict[str, Any]]) -> list[dict[str, Any]]:
            out_g: list[dict[str, Any]] = []
            for idx, p in enumerate(group):
                if idx > 0:
                    time.sleep(0.25)
                try:
                    r = self.probe_provider(p, persist=True)
                except Exception as e:
                    r = {"ok": False, "status": "unhealthy", "error": str(e), "latency_ms": 0}
                out_g.append({"id": p["id"], "name": p["name"], "model": p["model"], **r})
            return out_g

        results: list[dict[str, Any]] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(by_host))) as ex:
            futs = [ex.submit(_probe_host_group, g) for g in by_host.values()]
            for fut in concurrent.futures.as_completed(futs):
                results.extend(fut.result())
        return results

    def probe_ids(self, ids: list[int]) -> list[dict[str, Any]]:
        if not self.store or not ids:
            return []
        targets = [p for pid in ids if (p := self.store.get_llm_provider(int(pid))) is not None]
        return self._probe_batch_paced(targets)

    def probe_all(self, kind: str | None = None, only_untested_or_failed: bool = False) -> list[dict[str, Any]]:
        if not self.store:
            return []
        providers = self.store.list_llm_providers(kind=kind, mask_key=False)
        targets = [p for p in providers if p["enabled"]]
        if only_untested_or_failed:
            targets = [p for p in targets if p["status"] in ("untested", "unhealthy", "cooldown")]
        return self._probe_batch_paced(targets)

    def maybe_probe_failed_channels(self) -> None:
        """零浪费后台半开自愈：仅对冷却已到期/故障中的渠道做自适应退避探测，绝不对健康渠道烧钱。"""
        if not self.store:
            return
        now = time.time()
        if now - self._last_bg_probe < 45.0:
            return
        self._last_bg_probe = now
        rcfg = self.store.get_llm_routing_config()
        if not rcfg.get("auto_probe_failed", True):
            return

        to_probe: list[dict[str, Any]] = []
        for p in self.store.list_llm_providers(kind="chat", mask_key=False):
            if not p["enabled"]:
                continue
            if p["status"] not in ("cooldown", "unhealthy"):
                continue
            if float(p.get("cooldown_until") or 0) > now:
                continue
            fails = max(1, int(p.get("consecutive_fails") or 1))
            backoff = min(900.0, 60.0 * (2 ** min(fails - 1, 4)))
            if now - float(p.get("last_checked_at") or 0) >= backoff:
                to_probe.append(p)

        if to_probe:
            def _run():
                for p in to_probe[:2]:
                    log.info("后台半开自愈探活渠道: %s (%s)", p["name"], p["model"])
                    self.probe_provider(p, persist=True, timeout=15.0)

            threading.Thread(target=_run, name="llm-halfopen-probe", daemon=True).start()

    # ---------------- 路由选路 + 自动故障转移调用 ----------------
    def _select_candidates(self) -> list[dict[str, Any]]:
        if not self.store:
            return [{
                "id": 0,
                "name": "config.toml",
                "preset": "custom",
                "base_url": self.cfg.get("llm", "base_url", "https://api-inference.modelscope.cn/v1"),
                "api_key": self.cfg.api_key,
                "model": self.cfg.get("llm", "model", "Qwen/Qwen3.8-Flash-Next"),
                "priority": 10,
                "weight": 1,
                "status": "untested",
                "last_latency_ms": 0,
                "cooldown_until": 0,
                "consecutive_fails": 0,
            }]

        now = time.time()
        enabled = [p for p in self.store.list_llm_providers(kind="chat", mask_key=False) if p["enabled"]]
        if not enabled:
            return []

        strategy = self.store.get_llm_routing_config().get("strategy", "priority")

        active: list[dict[str, Any]] = []
        cooling: list[dict[str, Any]] = []
        for p in enabled:
            cd_until = float(p.get("cooldown_until") or 0)
            if cd_until > now:
                cooling.append(p)
            else:
                active.append(p)

        # 把 healthy / untested 放在前面，degraded 放中段，冷却已满的 unhealthy 放后面
        def _rank_tier(p: dict) -> int:
            st = p.get("status", "untested")
            if st == "healthy":
                return 0
            if st == "untested":
                return 1
            if st == "degraded":
                return 2
            return 3

        if strategy == "fastest":
            active.sort(key=lambda p: (_rank_tier(p), p["last_latency_ms"] if p["last_latency_ms"] > 0 else 99999, p["priority"], p["id"]))
        elif strategy == "round_robin":
            top_tier = [p for p in active if _rank_tier(p) <= 1]
            others = [p for p in active if _rank_tier(p) > 1]
            if len(top_tier) > 1:
                expanded: list[dict[str, Any]] = []
                for p in top_tier:
                    expanded.extend([p] * max(1, min(5, int(p.get("weight") or 1))))
                with self._rr_lock:
                    start_idx = self._rr_cursor % len(expanded)
                    self._rr_cursor += 1
                chosen_first = expanded[start_idx]
                ordered_top = [chosen_first] + [p for p in top_tier if p["id"] != chosen_first["id"]]
                active = ordered_top + others
        else:
            # priority：按优先级顺次兜底（同优先级健康优先）
            active.sort(key=lambda p: (p["priority"], _rank_tier(p), p["id"]))

        # 冷却中的渠道一律不参与本次调用：后台 maybe_probe_failed_channels 会在冷却到期后零浪费探测恢复
        return active

    def call_json(self, messages: list[dict]) -> tuple[dict[str, Any], str, int]:
        candidates = self._select_candidates()
        if not candidates:
            raise LLMExhaustedError(
                "没有可用的模型渠道：渠道池为空、全部被禁用，或全部处于冷却中（冷却到期后会自动探测恢复）"
            )

        errors_log: list[str] = []
        for idx, ch in enumerate(candidates):
            pid = int(ch.get("id") or 0)
            base_url = normalize_base_url(str(ch.get("base_url") or ""))
            api_key = str(ch.get("api_key") or "").strip()
            model = str(ch.get("model") or "").strip()
            ch_name = str(ch.get("name") or model)

            if not base_url or not model:
                continue

            # 单通道最多尝试 2 种底层栈（仅在瞬时网络/5xx 断连时重试短连接；鉴权/限流/余额错立即切下一渠道）
            for sub_try in range(2):
                t0 = time.time()
                try:
                    if sub_try == 0:
                        raw, usage = self._openai_stream_once(
                            base_url, api_key, model, messages,
                            self.max_tokens, self.temperature, self.timeout,
                        )
                    else:
                        raw, usage = self._urllib_chat_once(
                            base_url, api_key, model, messages,
                            self.max_tokens, self.temperature, self.timeout,
                        )
                    parsed = extract_json_object(raw)
                    ms = int((time.time() - t0) * 1000)
                    if pid and self.store:
                        self.store.record_provider_call_result(pid, ok=True, latency_ms=ms, json_ok=True)
                        self.store.record_llm_usage(
                            provider_id=pid,
                            provider_name=ch_name,
                            model=model,
                            prompt_tokens=int(usage.get("prompt_tokens") or 0),
                            completion_tokens=int(usage.get("completion_tokens") or 0),
                        )
                    used_label = f"{ch_name} ({model})"
                    log.info("LLM 路由调用成功 channel=%s latency=%dms (第 %d 候选)", used_label, ms, idx + 1)
                    return parsed, used_label, ms
                except Exception as e:
                    ms = int((time.time() - t0) * 1000)
                    st, cd, diag, can_retry_same = classify_error(e, consecutive_fails=int(ch.get("consecutive_fails") or 0))
                    log.warning("LLM 渠道 [%s] 第 %d 次尝试失败: %s -> %s", ch_name, sub_try + 1, e, diag)
                    if sub_try == 0 and can_retry_same:
                        time.sleep(0.8)
                        continue
                    if pid and self.store:
                        self.store.record_provider_call_result(pid, ok=False, latency_ms=ms, error=diag, cooldown_seconds=cd, status=st)
                    errors_log.append(f"[{ch_name}] {diag}")
                    break

        raise LLMExhaustedError(f"已依次轮询 {len(candidates)} 个模型渠道均失败：" + "；".join(errors_log[:4]))
