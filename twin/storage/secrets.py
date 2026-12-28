"""本机密钥与控制台令牌安全存储（修补 #1）。

设计原则：
1. 新主密钥严格使用 ``secrets.token_bytes(32)``（严禁时间戳+路径哈希）；
2. Windows 下优先使用 DPAPI（``CryptProtectData`` / ``CryptUnprotectData``）保护磁盘密钥；
   POSIX 下使用 ``os.open(..., 0o600)`` + 原子 ``os.replace``；
3. 严禁加密失败后静默退回明文落盘；解密损坏显式抛 ``SecretDecryptError``。
"""
from __future__ import annotations

import base64
import ctypes
import logging
import os
import secrets
import tempfile
from pathlib import Path

from twin.config import DATA

log = logging.getLogger("twin.storage.secrets")

SECRET_FILE = DATA / ".secret_key"
_ENC_PREFIX = "enc:v1:"
_DPAPI_PREFIX = "dpapi:"
_RAW_PREFIX = "raw:"


class SecretStorageError(RuntimeError):
    """密钥生成、读取或加密失败（禁止静默回退为明文存储）。"""


class SecretDecryptError(SecretStorageError):
    """已加密密文损坏或主密钥不匹配，无法解密。"""


def _dpapi_protect(data: bytes) -> bytes | None:
    if os.name != "nt":
        return None
    try:
        from ctypes import wintypes

        class _BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        crypt32 = ctypes.windll.crypt32  # type: ignore[attr-defined]
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        buf = ctypes.create_string_buffer(data, len(data))
        in_blob = _BLOB(len(data), buf)
        out_blob = _BLOB()
        if not crypt32.CryptProtectData(ctypes.byref(in_blob), "twin-secret", None, None, None, 0, ctypes.byref(out_blob)):
            return None
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            kernel32.LocalFree(out_blob.pbData)
    except Exception as exc:  # noqa: BLE001
        log.warning("Windows DPAPI 保护不可用，将退回受限文件写入：%s", exc)
        return None


def _dpapi_unprotect(data: bytes) -> bytes | None:
    if os.name != "nt":
        return None
    try:
        from ctypes import wintypes

        class _BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        crypt32 = ctypes.windll.crypt32  # type: ignore[attr-defined]
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        buf = ctypes.create_string_buffer(data, len(data))
        in_blob = _BLOB(len(data), buf)
        out_blob = _BLOB()
        if not crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)):
            return None
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            kernel32.LocalFree(out_blob.pbData)
    except Exception as exc:  # noqa: BLE001
        log.warning("Windows DPAPI 解密失败：%s", exc)
        return None


def _atomic_write_private_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        if os.name != "nt":
            try:
                os.fchmod(fd, 0o600)
            except OSError as exc:
                log.warning("设置临时文件权限 0o600 失败 (%s)：%s", path, exc)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
        if os.name != "nt":
            try:
                os.chmod(path, 0o600)
            except OSError as exc:
                log.warning("设置文件权限 0o600 失败 (%s)：%s", path, exc)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _load_or_create_master_key(secret_file: Path | None = None) -> bytes:
    path = Path(secret_file or SECRET_FILE)
    if path.is_file():
        try:
            raw_text = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise SecretStorageError(f"无法读取主密钥文件 {path}: {exc}") from exc
        if raw_text:
            try:
                if raw_text.startswith(_DPAPI_PREFIX):
                    blob = base64.urlsafe_b64decode(raw_text[len(_DPAPI_PREFIX) :])
                    unprotected = _dpapi_unprotect(blob)
                    if unprotected is None or len(unprotected) != 32:
                        raise SecretStorageError(f"DPAPI 主密钥解密失败：{path}")
                    return unprotected
                if raw_text.startswith(_RAW_PREFIX):
                    key = base64.urlsafe_b64decode(raw_text[len(_RAW_PREFIX) :])
                else:
                    # 兼容旧版直接存储 base64(32 bytes) 的密钥文件
                    key = base64.urlsafe_b64decode(raw_text)
                if len(key) != 32:
                    raise SecretStorageError(f"主密钥长度非法 ({len(key)} != 32)：{path}")
                return key
            except SecretStorageError:
                raise
            except Exception as exc:
                raise SecretStorageError(f"主密钥文件格式损坏 {path}: {exc}") from exc

    key = secrets.token_bytes(32)
    protected = _dpapi_protect(key)
    encoded = (
        _DPAPI_PREFIX + base64.urlsafe_b64encode(protected).decode("ascii")
        if protected is not None
        else _RAW_PREFIX + base64.urlsafe_b64encode(key).decode("ascii")
    )
    try:
        _atomic_write_private_text(path, encoded)
    except OSError as exc:
        raise SecretStorageError(f"无法持久化主密钥文件 {path}: {exc}") from exc
    return key


def _fernet(secret_file: Path | None = None):
    try:
        from cryptography.fernet import Fernet
    except ImportError as exc:
        raise SecretStorageError("缺少 cryptography 依赖，无法加密敏感密钥") from exc
    return Fernet(base64.urlsafe_b64encode(_load_or_create_master_key(secret_file)))


def encrypt_secret(plain: str, *, secret_file: Path | None = None) -> str:
    """加密敏感字符串；空串返回空串，失败显式抛 ``SecretStorageError``（绝不静默写明文）。"""
    s = (plain or "").strip()
    if not s or s.startswith(_ENC_PREFIX):
        return s
    try:
        return _ENC_PREFIX + _fernet(secret_file).encrypt(s.encode("utf-8")).decode("ascii")
    except SecretStorageError:
        raise
    except Exception as exc:
        raise SecretStorageError(f"敏感密钥加密失败：{exc}") from exc


def decrypt_secret(stored: str, *, secret_file: Path | None = None) -> str:
    """解密 ``enc:v1:`` 密文；无前缀兼容旧版明文读取；密文损坏抛 ``SecretDecryptError``。"""
    s = (stored or "").strip()
    if not s or not s.startswith(_ENC_PREFIX):
        return s
    token = s[len(_ENC_PREFIX) :].encode("ascii", errors="strict")
    try:
        return _fernet(secret_file).decrypt(token).decode("utf-8")
    except SecretDecryptError:
        raise
    except Exception as exc:
        raise SecretDecryptError(f"敏感密钥解密失败（密钥不匹配或密文已损坏）：{exc}") from exc


def read_panel_token(token_file: Path, configured: str = "") -> str:
    """读取控制台令牌（供 MCP 与其他本地客户端复用），不主动新建文件。"""
    cfg_tok = (configured or "").strip()
    if cfg_tok:
        return cfg_tok
    path = Path(token_file)
    if not path.is_file():
        return ""
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        log.warning("读取控制台令牌失败 (%s)：%s", path, exc)
        return ""
    if raw.startswith(_DPAPI_PREFIX):
        try:
            blob = base64.urlsafe_b64decode(raw[len(_DPAPI_PREFIX) :])
            plain = _dpapi_unprotect(blob)
            return plain.decode("utf-8").strip() if plain else ""
        except Exception as exc:  # noqa: BLE001
            log.warning("解密 DPAPI 控制台令牌失败 (%s)：%s", path, exc)
            return ""
    return raw


def load_or_create_panel_token(token_file: Path, configured: str = "") -> str:
    """读取或创建高熵控制台鉴权令牌（优先 config.toml，其次本地持久化文件）。"""
    existing = read_panel_token(token_file, configured=configured)
    if existing:
        return existing
    token = secrets.token_urlsafe(32)
    path = Path(token_file)
    protected = _dpapi_protect(token.encode("utf-8"))
    payload = _DPAPI_PREFIX + base64.urlsafe_b64encode(protected).decode("ascii") if protected is not None else token
    try:
        _atomic_write_private_text(path, payload)
    except OSError as exc:
        log.warning("无法持久化控制台令牌，本次运行使用内存令牌：%s", exc)
    return token
