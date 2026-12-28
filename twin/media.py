"""照片管理 v2：带场景标签与时段匹配的真实相册库 + 魔搭风景/美食实拍生图。"""
from __future__ import annotations

import base64
import io
import ipaddress
import json
import logging
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from .config import PHOTOS_GEN, PHOTOS_REAL
from .guards import validate_gen_image_prompt

log = logging.getLogger("twin.media")
IMG_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
MAX_PHOTO_BYTES = 15 * 1024 * 1024  # 15MB 单图上限
_ALLOWED_IMAGE_FORMATS = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}


def _verify_image_bytes(raw: bytes) -> str:
    """使用 Pillow 校验真实图片并返回规范扩展名；非法数据抛 ValueError。"""
    if not raw:
        raise ValueError("图片内容为空")
    if len(raw) > MAX_PHOTO_BYTES:
        raise ValueError(f"单张图片超过 {MAX_PHOTO_BYTES // (1024 * 1024)}MB 上限")
    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(io.BytesIO(raw)) as im:
            fmt = (im.format or "").upper()
            im.verify()
    except (UnidentifiedImageError, OSError, SyntaxError) as exc:
        raise ValueError(f"文件内容不是有效图片：{exc}") from exc
    if fmt not in _ALLOWED_IMAGE_FORMATS:
        raise ValueError(f"不支持的图片格式：{fmt or '未知'}（仅支持 JPG/PNG/WEBP）")
    return _ALLOWED_IMAGE_FORMATS[fmt]


def _is_safe_download_url(url: str) -> bool:
    """SSRF 防护：仅允许公网 http/https 且拒绝内网/回环/链路本地/保留 IP。"""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.strip().lower()
    if host in ("localhost", "ip6-localhost") or host.endswith(".local"):
        return False
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        ip_str = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            return False
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            return False
    return True


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        abs_url = urllib.parse.urljoin(req.full_url, newurl)
        if not _is_safe_download_url(abs_url):
            raise urllib.error.URLError(f"拒绝重定向到非公网地址：{abs_url}")
        return super().redirect_request(req, fp, code, msg, headers, abs_url)


def _unique_photo_name(prefix: str, ext: str) -> str:
    return f"{prefix}_{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}{ext}"


class MediaManager:
    def __init__(self, cfg, store, real_dir: Path | None = None):
        self.cfg = cfg
        self.store = store
        self.real_dir = Path(real_dir or PHOTOS_REAL)
        self.sync_disk_real_photos()

    def sync_disk_real_photos(self) -> None:
        """把用户直接拖进 photos/real 文件夹的图片也自动纳入目录表。"""
        self.real_dir.mkdir(parents=True, exist_ok=True)
        known = {str(Path(x["path"]).resolve()) for x in self.store.list_real_catalog(include_missing=True)}
        for p in self.real_dir.iterdir():
            if p.is_file() and p.suffix.lower() in IMG_EXTS and str(p.resolve()) not in known:
                stem = p.stem
                cat = "scenery" if any(w in stem for w in ("景", "云", "街", "路", "夜", "雨", "天")) else "food"
                self.store.register_real_photo(str(p.resolve()), p.name, cat, stem, "any")

    def save_uploaded_photo(self, filename: str, b64_data: str, category: str, caption: str, time_fit: str = "any") -> dict:
        self.real_dir.mkdir(parents=True, exist_ok=True)
        payload = b64_data.split(",", 1)[1] if "," in b64_data else b64_data
        try:
            raw = base64.b64decode(payload, validate=True)
        except Exception as exc:
            raise ValueError(f"图片 Base64 数据非法：{exc}") from exc
        real_ext = _verify_image_bytes(raw)
        stem = re.sub(r"[^\w\u4e00-\u9fff.\-]+", "_", Path(filename).stem).strip("._") or "photo"
        safe_name = _unique_photo_name(stem[:48], real_ext)
        dst = (self.real_dir / safe_name).resolve()
        dst.write_bytes(raw)
        self.store.register_real_photo(str(dst), dst.name, category, caption or stem, time_fit)
        return {"path": str(dst), "filename": dst.name}

    def available_catalog_for(self, wxid: str) -> list[dict]:
        used = self.store.photos_sent_to(wxid)
        hr = time.localtime().tm_hour
        cur_slot = "night" if (hr >= 19 or hr < 6) else "day"
        out = []
        for item in self.store.list_real_catalog(only_real=True):
            if str(Path(item["path"]).resolve()) in used:
                continue
            tf = item.get("time_fit", "any")
            if tf in ("any", cur_slot):
                out.append(item)
        return out

    def pick_real_photo(self, wxid: str, tag_hint: str = "", category: str = "") -> Path | None:
        cands = self.available_catalog_for(wxid)
        if not cands:
            return None
        hint = (tag_hint or "").strip().lower()
        cat = (category or "").strip().lower()
        if hint:
            # 优先精确子串匹配，其次按字符重叠打分（解决如“晚饭牛肉面”匹配“红烧牛肉面”）
            for c in cands:
                fn_l, cap_l = c["filename"].lower(), c["caption"].lower()
                if hint in fn_l or hint in cap_l or (cap_l and cap_l in hint):
                    return Path(c["path"])
            hset = set(hint)
            best = max(cands, key=lambda c: len(hset & set((c["caption"] + c["filename"]).lower())))
            if len(hset & set((best["caption"] + best["filename"]).lower())) >= 2:
                return Path(best["path"])
        if cat:
            for c in cands:
                if c["category"].lower() == cat:
                    return Path(c["path"])
        return Path(cands[0]["path"])

    def generate_scenery_or_food(self, category: str, prompt: str) -> Path | None:
        if not self.cfg.get("image", "enabled", True):
            return None
        max_day = int(self.cfg.get("image", "max_per_day", 3))
        if self.store.generated_count_today() >= max_day:
            log.info("今日生图已达上限 (%d)，跳过配图", max_day)
            return None

        ok, safe_or_reason = validate_gen_image_prompt(category, prompt)
        if not ok:
            log.warning("生图请求被底线拦截: %s", safe_or_reason)
            return None

        poll_timeout = int(self.cfg.get("image", "poll_timeout", 150))
        # 优先使用渠道池中启用的生图供应商（按优先级依次兜底），兼容魔搭异步与标准 OpenAI 同步生图接口
        img_channels = [p for p in self.store.list_llm_providers(kind="image", mask_key=False) if p["enabled"]]
        if not img_channels:
            token = self.cfg.api_key
            if not token:
                return None
            img_channels = [{
                "id": 0,
                "name": "默认生图",
                "base_url": self.cfg.get("llm", "base_url", "https://api-inference.modelscope.cn/v1"),
                "api_key": token,
                "model": self.cfg.get("image", "model", "Qwen/Qwen-Image"),
            }]

        from .llm import normalize_base_url

        for ch in img_channels:
            base = normalize_base_url(str(ch.get("base_url") or ""))
            token = str(ch.get("api_key") or "").strip()
            model = str(ch.get("model") or "").strip()
            pid = int(ch.get("id") or 0)
            if not base or not model:
                continue
            is_modelscope = "modelscope.cn" in base.lower()
            headers = {
                "Content-Type": "application/json",
                "User-Agent": "Twin-RelayClient/5.0",
            }
            if token:
                headers["Authorization"] = f"Bearer {token}"
            if is_modelscope:
                headers["X-ModelScope-Async-Mode"] = "true"
            payload = json.dumps({"model": model, "prompt": safe_or_reason, "size": "1024x1024"}).encode("utf-8")
            t0 = time.time()
            sub = None
            last_err = ""
            for attempt in range(2):
                try:
                    req = urllib.request.Request(f"{base}/images/generations", data=payload, headers=headers)
                    with urllib.request.urlopen(req, timeout=45) as resp:
                        sub = json.loads(resp.read().decode("utf-8"))
                    break
                except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError, RuntimeError) as e:
                    last_err = str(e)
                    log.warning("生图渠道 [%s] 第 %d/2 次提交异常: %s", ch.get("name"), attempt + 1, e)
                    time.sleep(1.5)
            if not sub:
                if pid:
                    self.store.record_provider_call_result(pid, ok=False, latency_ms=int((time.time() - t0) * 1000), error=last_err[:180], cooldown_seconds=60.0)
                continue

            task_id = sub.get("task_id")
            if not task_id:
                item0 = (sub.get("data") or [{}])[0]
                img_ref = item0.get("url") or item0.get("b64_json") or ""
                out_p = self._download_img(img_ref, category) if img_ref else None
                if out_p:
                    if pid:
                        self.store.record_provider_call_result(pid, ok=True, latency_ms=int((time.time() - t0) * 1000))
                    return out_p
                continue

            deadline = time.time() + poll_timeout
            while time.time() < deadline:
                time.sleep(4)
                try:
                    treq = urllib.request.Request(
                        f"{base}/tasks/{task_id}",
                        headers={"Authorization": f"Bearer {token}", "X-ModelScope-Task-Type": "image_generation"},
                    )
                    with urllib.request.urlopen(treq, timeout=25) as tresp:
                        td = json.loads(tresp.read().decode("utf-8"))
                except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError) as e:
                    log.warning("魔搭生图轮询瞬时网络抖动，继续等待原任务: %s", e)
                    continue
                st = td.get("task_status")
                if st == "SUCCEED":
                    urls = td.get("output_images") or (td.get("outputs") or {}).get("output_images") or []
                    out_p = self._download_img(urls[0], category) if urls else None
                    if out_p and pid:
                        self.store.record_provider_call_result(pid, ok=True, latency_ms=int((time.time() - t0) * 1000))
                    if out_p:
                        return out_p
                    break
                if st == "FAILED":
                    if pid:
                        self.store.record_provider_call_result(pid, ok=False, latency_ms=int((time.time() - t0) * 1000), error="生图任务失败", cooldown_seconds=60.0)
                    break
        return None

    def _download_img(self, url_or_b64: str, category: str) -> Path | None:
        PHOTOS_GEN.mkdir(parents=True, exist_ok=True)
        raw: bytes | None = None
        if url_or_b64.startswith("http"):
            if not _is_safe_download_url(url_or_b64):
                log.warning("拒绝下载非公网图片地址（SSRF 防护）：%s", url_or_b64[:120])
                return None
            opener = urllib.request.build_opener(_SafeRedirectHandler())
            for attempt in range(3):
                try:
                    req = urllib.request.Request(url_or_b64, headers={"User-Agent": "Twin-RelayClient/5.0"})
                    with opener.open(req, timeout=35) as r:
                        ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                        if ctype and not ctype.startswith("image/"):
                            log.warning("下载图片 Content-Type 非 image/* (%s)，已拒绝", ctype)
                            return None
                        data = r.read(MAX_PHOTO_BYTES + 1)
                        if len(data) > MAX_PHOTO_BYTES:
                            log.warning("下载图片超过 %dMB 上限，已拒绝", MAX_PHOTO_BYTES // (1024 * 1024))
                            return None
                        raw = data
                    break
                except Exception as e:  # noqa: BLE001
                    log.warning("下载生成图片第 %d/3 次异常: %s", attempt + 1, e)
                    time.sleep(2)
            if raw is None:
                return None
        else:
            payload = url_or_b64.split(",", 1)[1] if "," in url_or_b64 else url_or_b64
            try:
                raw = base64.b64decode(payload, validate=True)
            except Exception as exc:  # noqa: BLE001
                log.warning("解码生成图片 Base64 失败：%s", exc)
                return None
        try:
            real_ext = _verify_image_bytes(raw)
        except ValueError as exc:
            log.warning("生成图片校验失败：%s", exc)
            return None
        safe_cat = re.sub(r"[^a-zA-Z0-9_-]+", "_", category or "gen")[:20] or "gen"
        out = PHOTOS_GEN / _unique_photo_name(safe_cat, real_ext)
        out.write_bytes(raw)
        self.store.record_photo_generated(str(out.resolve()))
        return out.resolve()

    def resolve_photo(self, wxid: str, photo_spec: dict) -> tuple[Path | None, str]:
        """聊天中实时触发的配图决策：
        1. 始终优先从本人逐张标注的真实相册里匹配未对该人发过的照片；
        2. 仅当无匹配真图、模型判定此刻非常适合配图、且用户开启了「按需即时 AI 生图」时，才现场结合用户生活偏好生成 1 张。
        """
        action = (photo_spec or {}).get("action", "none")
        if action in ("none", "", None):
            return None, ""
        hint = str(photo_spec.get("tag_or_prompt") or "").strip()
        cat = str(photo_spec.get("category") or "food").strip()
        real = self.pick_real_photo(wxid, hint, cat)
        if real:
            return real, "real"
        if action == "generate":
            policy = self.store.get_photo_policy()
            if not policy.get("allow_on_demand_ai", True):
                return None, ""
            owner = self.store.get_owner_profile()
            city_hint = f"{owner.get('city')}日常环境，" if owner.get("city") else ""
            vibe_hint = policy.get("vibe_pref") or "手机第一视角随手拍自然光"
            full_prompt = f"{city_hint}{hint}，{vibe_hint}"
            gen = self.generate_scenery_or_food(cat, full_prompt)
            if gen:
                return gen, "generated"
        return None, ""

    def plan_and_backfill_photos(
        self,
        llm,
        owner_profile: dict,
        count: int,
        food_pref: str,
        scene_pref: str,
        vibe_pref: str,
        on_progress=None,
    ) -> list[dict]:
        """当用户上传的真实照片不足门槛时，根据问询到的生活需求，规划并调用魔搭 AI 补齐日常实拍切片图。"""
        count = max(1, min(6, int(count)))
        plan_msgs = [
            {
                "role": "system",
                "content": (
                    "你是日常摄影生活切片策划师。请根据主人的生活画像与补图需求，设计一组极其自然的‘手机随手拍第一视角生活照’方案。"
                    "铁律：只允许 food（餐饮美食桌面局部）或 scenery（通勤街景/晚霞/公园/雨天窗景），只正面描写食物、器皿、建筑、光线与自然景色本身，不要出现任何人物或否定性提示词。"
                    "只输出唯一 JSON：{\"items\": [{\"category\": \"food|scenery\", \"time_fit\": \"any|day|night\", \"caption\": \"12字内简短生活图注\", \"prompt\": \"详细的手机实拍画面正面描述（光线、器皿或街景细节、轻微日常真实感）\"}]}"
                ),
            },
            {
                "role": "user",
                "content": (
                    f"需要生成张数：{count}\n"
                    f"主人城市与职业：{owner_profile.get('city','')} {owner_profile.get('occupation','')}\n"
                    f"主人日常兴趣：{owner_profile.get('hobbies','')}\n"
                    f"1. 常吃食物/饮品偏好：{food_pref or '家常面食、咖啡、简餐'}\n"
                    f"2. 常处城市街景/环境：{scene_pref or '下班街角晚霞、绿植步道'}\n"
                    f"3. 画面质感偏好：{vibe_pref or 'iPhone 随手拍自然光，不加滤镜有烟火气'}"
                ),
            },
        ]
        if on_progress:
            on_progress({"running": True, "step": f"正在根据你的生活偏好构思 {count} 个实拍场景...", "done": 0, "total": count})

        try:
            plan_obj, _, _ = llm.call_json(plan_msgs)
            specs = (plan_obj.get("items") or [])[:count]
        except Exception as exc:  # noqa: BLE001
            log.warning("AI 生图场景规划失败，回退默认模板: %s", exc)
            specs = []

        while len(specs) < count:
            idx = len(specs)
            if idx % 2 == 0:
                specs.append({
                    "category": "food",
                    "time_fit": "any",
                    "caption": food_pref[:14] if food_pref else "日常简餐随手拍",
                    "prompt": f"{food_pref or '热气腾腾的牛肉面和冰美式放在木质餐桌上'}，手机第一视角俯拍，桌面自然室内光线",
                })
            else:
                specs.append({
                    "category": "scenery",
                    "time_fit": "night" if "夜" in (scene_pref or "") or "晚" in (scene_pref or "") else "any",
                    "caption": scene_pref[:14] if scene_pref else "傍晚散步随手拍",
                    "prompt": f"{scene_pref or '城市街角傍晚粉橘色晚霞与行道树剪影'}，手机随手仰拍，真实街头氛围",
                })

        created: list[dict] = []
        for idx, sp in enumerate(specs, start=1):
            cat = "scenery" if str(sp.get("category")).lower() == "scenery" else "food"
            cap = str(sp.get("caption") or f"日常切片{idx}").strip()
            tfit = str(sp.get("time_fit") or "any")
            if tfit not in ("any", "day", "night"):
                tfit = "any"
            if on_progress:
                on_progress({"running": True, "step": f"正在调用魔搭 AI 生成第 {idx}/{count} 张：「{cap}」（约需25~45秒）...", "done": idx - 1, "total": count})

            gen_path = self.generate_scenery_or_food(cat, str(sp.get("prompt") or cap))
            if gen_path and gen_path.exists():
                self.store.register_real_photo(str(gen_path), gen_path.name, cat, cap, tfit, source="ai_fill")
                created.append({"path": str(gen_path), "filename": gen_path.name, "category": cat, "caption": cap, "source": "ai_fill"})
            elif self.store.generated_count_today() >= int(self.cfg.get("image", "max_per_day", 3)):
                if on_progress:
                    on_progress({"running": False, "step": f"已达今日生图上限，仅补齐 {len(created)}/{count} 张（可在配置调高 max_per_day）", "done": len(created), "total": count})
                break

        if on_progress:
            on_progress({"running": False, "step": f"已完成 {len(created)}/{count} 张照片补齐", "done": len(created), "total": count})
        return created
