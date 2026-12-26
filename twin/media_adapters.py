"""富媒体解析可插拔适配器协议与最小可用实现（问题 #24）。

提供语音（silkdec + ASR）与图片（VLM）的 ``Protocol`` 契约、默认 ``Noop`` 实现、
OpenAI 兼容接口的按需最小实现，以及只读能力探测函数。
所有实现均**不会**在初始化时主动发起网络请求，Linux 缺失 ``silkdec`` 时优雅降级。
"""
from __future__ import annotations

import base64
import io
import logging
import os
import re
import shutil
import sys
import urllib.parse
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from twin.privacy import _to_bool, redact_text

log = logging.getLogger("twin.media_adapters")

DEFAULT_ASR_MAX_BYTES = 25 * 1024 * 1024  # 25MB
DEFAULT_VLM_MAX_BYTES = 10 * 1024 * 1024  # 10MB
DEFAULT_ADAPTER_TIMEOUT = 30.0

_BUNDLED_SILKDEC = (
    Path(__file__).resolve().parent.parent / "vendor" / "wechatauto_fork" / "wechatauto" / "bin" / "silkdec.exe"
)


_MASK_MARKER_RE = re.compile(r"\.\.\.|…|\*{3,}")


def _safe_client_api_key(client: Any) -> str:
    """安全读取客户端实例的 api_key 属性，防止抛错 @property 在 except 块内泄漏原始 __context__。"""
    if client is None:
        return ""
    try:
        val = getattr(client, "api_key", "")
    except Exception:  # noqa: BLE001 - 防御自定义 client 的 api_key @property 抛错掩盖脱敏结果
        return ""
    return val if isinstance(val, str) else ""


def _build_key_variant_pattern(key: str) -> re.Pattern[str]:
    """构造无量词线性正则，匹配原串、大小写 URL 编码、safe="/" 部分编码、JSON 转义及混合形态。"""
    parts: list[str] = []
    for ch in key:
        alts: list[str] = []
        if ch == "\\":
            alts.append(r"\\\\")
        elif ch == "/":
            alts.append(r"\\/")
        elif ch == " ":
            alts.append(r"\+")
        alts.append(re.escape(ch))
        quoted = urllib.parse.quote(ch, safe="")
        if quoted != ch:
            alts.append(re.escape(quoted))
        if ord(ch) < 0x80 and (ch in "+/=\\" or quoted != ch):
            alts.append(re.escape(f"\\u{ord(ch):04x}"))
        parts.append(alts[0] if len(alts) == 1 else "(?:" + "|".join(alts) + ")")
    return re.compile("".join(parts), re.IGNORECASE)


def _redact_truncated_key(msg: str, key: str) -> str:
    """脱敏前后截断与星号掩码回显（边界受限、无嵌套量词防 ReDoS，两侧各最多 64 字符）。"""
    trunc_pat = re.compile(re.escape(key[:6]) + r"([^\s\"']{0,200}?)" + re.escape(key[-4:]))

    def _replace(m: re.Match[str]) -> str:
        mid = m.group(1)
        mid_len = len(mid)
        for mk in _MASK_MARKER_RE.finditer(mid):
            if mk.start() <= 64 and (mid_len - mk.end()) <= 64:
                return "***"
        return m.group(0)

    return trunc_pat.sub(_replace, msg)


def _sanitize_exc_message(exc: Exception, *api_keys: Any) -> str:
    """脱敏异常文本中的 API Key（原串、URL/JSON 转义、前后截断/星号掩码片段及通用密钥模式）。"""
    msg = str(exc)
    keys: list[str] = []
    for raw_key in api_keys:
        if isinstance(raw_key, str):
            k = raw_key.strip()
            if len(k) >= 6 and k not in keys:
                keys.append(k)
    keys.sort(key=len, reverse=True)
    for key in keys:
        if len(key) >= 10:
            msg = _redact_truncated_key(msg, key)
        if len(key) <= 512:
            msg = _build_key_variant_pattern(key).sub("***", msg)
        else:
            variants = dict.fromkeys(
                (
                    key,
                    urllib.parse.quote(key, safe=""),
                    urllib.parse.quote_plus(key),
                    urllib.parse.quote(key, safe="/"),
                    key.replace("/", r"\/"),
                    key.replace("\\", r"\\"),
                    key.replace("+", r"\u002b").replace("/", r"\u002f").replace("=", r"\u003d"),
                )
            )
            for variant in variants:
                if variant:
                    msg = re.sub(re.escape(variant), "***", msg, flags=re.IGNORECASE)
    redacted, _, _ = redact_text(
        msg,
        {
            "enabled": True,
            "mask_secret": True,
            "mask_phone": False,
            "mask_id_card": False,
            "mask_bank_card": False,
            "mask_email": False,
        },
    )
    return redacted


def _is_native_executable(path: str) -> bool:
    if not os.path.isfile(path):
        return False
    if sys.platform == "win32":
        return True
    # 同时校验原始路径与符号链接真实目标后缀，防无后缀软链接绕过 .exe 拒绝
    if Path(path).suffix.lower() == ".exe":
        return False
    try:
        if Path(path).resolve().suffix.lower() == ".exe":
            return False
    except OSError:
        return False
    return os.access(path, os.X_OK)


@runtime_checkable
class VoiceTranscriber(Protocol):
    """语音转文字适配器协议。"""

    def transcribe(self, audio_path: Path, *, language: str = "zh") -> str | None:
        ...


@runtime_checkable
class ImageDescriber(Protocol):
    """图片视觉描述适配器协议。"""

    def describe(self, image_path: Path, hint: str = "") -> str | None:
        ...


class NoopVoiceTranscriber:
    """默认空实现：关闭语音转写时直接返回 None。"""

    def transcribe(self, audio_path: Path, *, language: str = "zh") -> str | None:
        return None


class NoopImageDescriber:
    """默认空实现：关闭图片理解时直接返回 None。"""

    def describe(self, image_path: Path, hint: str = "") -> str | None:
        return None


def find_silkdec_binary(*, allow_non_native: bool = False) -> str | None:
    """定位可用 SILK 解码器（优先环境变量 WECHATAUTO_SILKDEC）。

    - Windows 端依次查找环境变量、仓内 ``vendor/wechatauto_fork/wechatauto/bin/silkdec.exe`` 与 ``PATH``。
    - Linux/macOS 端对环境变量与 ``PATH`` 均校验可执行权限且拒绝 ``.exe``；
      缺失时优雅返回 ``None``，传入 ``allow_non_native=True`` 时可额外返回仓内 ``silkdec.exe`` 供状态展示。
    """
    env_bin = (os.environ.get("WECHATAUTO_SILKDEC") or "").strip()
    if env_bin and _is_native_executable(env_bin):
        return env_bin

    if sys.platform == "win32":
        if _BUNDLED_SILKDEC.is_file():
            return str(_BUNDLED_SILKDEC)
        return shutil.which("silkdec") or shutil.which("silkdec.exe")

    native = shutil.which("silkdec")
    if native and _is_native_executable(native):
        return native
    if allow_non_native and _BUNDLED_SILKDEC.is_file():
        return str(_BUNDLED_SILKDEC)
    return None


def _detect_image_mime(image_path: Path, raw: bytes) -> str:
    """严格基于文件魔数识别图片 MIME（拒绝扩展名伪造文件）。"""
    del image_path
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"RIFF") and len(raw) >= 12 and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return ""


class OpenAIWhisperTranscriber:
    """OpenAI 兼容音频转写适配器（初始化不发网络请求，带文件大小与超时保护）。"""

    def __init__(
        self,
        *,
        api_key: str = "",
        base_url: str = "",
        model: str = "whisper-1",
        timeout: float = DEFAULT_ADAPTER_TIMEOUT,
        max_bytes: int = DEFAULT_ASR_MAX_BYTES,
        client: Any = None,
    ) -> None:
        self.api_key = (api_key or "").strip()
        self.base_url = base_url
        self.model = model
        self.timeout = max(1.0, float(timeout))
        self.max_bytes = max(1, int(max_bytes))
        self._client = client

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        key = (self.api_key or "").strip()
        if not key:
            raise ValueError("未配置 ASR api_key")
        from openai import OpenAI

        kwargs: dict[str, Any] = {"api_key": key, "timeout": self.timeout, "max_retries": 0}
        if self.base_url:
            kwargs["base_url"] = self.base_url
        self._client = OpenAI(**kwargs)
        return self._client

    def transcribe(self, audio_path: Path, *, language: str = "zh") -> str | None:
        path = Path(audio_path)
        if not path.is_file():
            log.debug("音频文件不存在，跳过转写: %s", path)
            return None
        with path.open("rb") as fh:
            raw = fh.read(self.max_bytes + 1)
        if not raw or len(raw) > self.max_bytes:
            log.warning("音频文件大小超限或为空 (%d B，上限 %d B): %s", len(raw), self.max_bytes, path)
            return None
        buf = io.BytesIO(raw)
        buf.name = path.name
        resp: Any = None
        err_msg: str | None = None
        missing_key_msg: str | None = None
        try:
            client = self._get_client()
            resp = client.audio.transcriptions.create(
                model=self.model,
                file=buf,
                language=language,
                timeout=self.timeout,
            )
        except ValueError as exc:
            raw_msg = str(exc)
            if raw_msg == "未配置 ASR api_key":
                missing_key_msg = raw_msg
            else:
                err_msg = _sanitize_exc_message(exc, self.api_key, _safe_client_api_key(self._client))
        except Exception as exc:  # noqa: BLE001 - 外部 OpenAI 兼容网关边界，脱敏回显密钥后在 except 外重抛以切断 __context__
            err_msg = _sanitize_exc_message(exc, self.api_key, _safe_client_api_key(self._client))
        if missing_key_msg is not None:
            raise ValueError(missing_key_msg)
        if err_msg is not None:
            raise RuntimeError(err_msg)
        text = getattr(resp, "text", None)
        if text is None and isinstance(resp, dict):
            text = resp.get("text")
        cleaned = str(text or "").strip()
        return cleaned or None


class OpenAIVisionDescriber:
    """OpenAI 兼容图片视觉描述适配器（初始化不发网络请求，带文件大小/格式与超时保护）。"""

    def __init__(
        self,
        *,
        api_key: str = "",
        base_url: str = "",
        model: str = "gpt-4o-mini",
        timeout: float = DEFAULT_ADAPTER_TIMEOUT,
        max_bytes: int = DEFAULT_VLM_MAX_BYTES,
        client: Any = None,
    ) -> None:
        self.api_key = (api_key or "").strip()
        self.base_url = base_url
        self.model = model
        self.timeout = max(1.0, float(timeout))
        self.max_bytes = max(1, int(max_bytes))
        self._client = client

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        key = (self.api_key or "").strip()
        if not key:
            raise ValueError("未配置 VLM api_key")
        from openai import OpenAI

        kwargs: dict[str, Any] = {"api_key": key, "timeout": self.timeout, "max_retries": 0}
        if self.base_url:
            kwargs["base_url"] = self.base_url
        self._client = OpenAI(**kwargs)
        return self._client

    def describe(self, image_path: Path, hint: str = "") -> str | None:
        path = Path(image_path)
        if not path.is_file():
            log.debug("图片文件不存在，跳过 VLM 描述: %s", path)
            return None
        with path.open("rb") as fh:
            raw = fh.read(self.max_bytes + 1)
        if not raw or len(raw) > self.max_bytes:
            log.warning("图片文件大小超限或为空 (%d B，上限 %d B): %s", len(raw), self.max_bytes, path)
            return None
        mime = _detect_image_mime(path, raw)
        if not mime:
            log.warning("不支持的图片格式或文件头不匹配，跳过 VLM 描述: %s", path)
            return None
        data_url = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
        prompt = "请用简洁客观的一句话描述这张聊天图片的核心内容（不超过 40 字）。"
        if hint.strip():
            prompt = f"{prompt}补充语境：{hint.strip()[:60]}"
        resp: Any = None
        err_msg: str | None = None
        missing_key_msg: str | None = None
        try:
            client = self._get_client()
            resp = client.chat.completions.create(
                model=self.model,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": data_url}},
                        ],
                    }
                ],
                max_tokens=120,
                timeout=self.timeout,
            )
        except ValueError as exc:
            raw_msg = str(exc)
            if raw_msg == "未配置 VLM api_key":
                missing_key_msg = raw_msg
            else:
                err_msg = _sanitize_exc_message(exc, self.api_key, _safe_client_api_key(self._client))
        except Exception as exc:  # noqa: BLE001 - 外部 OpenAI 兼容网关边界，脱敏回显密钥后在 except 外重抛以切断 __context__
            err_msg = _sanitize_exc_message(exc, self.api_key, _safe_client_api_key(self._client))
        if missing_key_msg is not None:
            raise ValueError(missing_key_msg)
        if err_msg is not None:
            raise RuntimeError(err_msg)
        choices = getattr(resp, "choices", None) or []
        if not choices:
            return None
        msg = getattr(choices[0], "message", None)
        content = getattr(msg, "content", None) if msg is not None else None
        cleaned = str(content or "").strip()
        return cleaned or None


def _cfg_get(cfg: Any, section: str, key: str, default: Any) -> Any:
    if cfg is None:
        return default
    getter = getattr(cfg, "get", None)
    if callable(getter):
        try:
            return getter(section, key, default)
        except TypeError:
            sec = getter(section, {})
            if isinstance(sec, dict):
                return sec.get(key, default)
    if isinstance(cfg, dict):
        sec = cfg.get(section)
        if isinstance(sec, dict):
            return sec.get(key, default)
    return default


def get_media_adapters_status(cfg: Any = None) -> dict[str, Any]:
    """返回富媒体扩展适配器只读状态（不含任何 API Key，供 Panel API 展示）。"""
    native_silkdec = find_silkdec_binary(allow_non_native=False)
    bundled_present = _BUNDLED_SILKDEC.is_file()
    voice_enabled = _to_bool(_cfg_get(cfg, "media_enrich", "voice_asr_enabled", False), False)
    image_enabled = _to_bool(_cfg_get(cfg, "media_enrich", "image_vlm_enabled", False), False)
    asr_model = str(_cfg_get(cfg, "media_enrich", "asr_model", "whisper-1") or "whisper-1")
    vlm_model = str(_cfg_get(cfg, "media_enrich", "vlm_model", "gpt-4o-mini") or "gpt-4o-mini")
    return {
        "platform": sys.platform,
        "silkdec_available": bool(native_silkdec),
        "silkdec_path": native_silkdec,
        "silkdec_bundled_present": bundled_present,
        "voice_asr_enabled": voice_enabled,
        "voice_asr_ready": bool(voice_enabled and native_silkdec),
        "image_vlm_enabled": image_enabled,
        "asr_model": asr_model,
        "vlm_model": vlm_model,
        "note": (
            "当前平台可直接调用 SILK 解码器"
            if native_silkdec
            else "当前非 Windows 平台无原生 silkdec，仓内保留 Windows silkdec.exe 供实机运行"
            if bundled_present
            else "未检测到 silkdec 解码器，语音消息将保留占位摘要"
        ),
    }
