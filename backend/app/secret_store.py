"""Windows DPAPI 密钥保护：磁盘上只保存密文，内存中始终是明文。

非 Windows 平台没有等价的本机用户绑定加密，为保证可用性退回明文，
并由设置文件权限收紧作为补偿措施。
"""

from __future__ import annotations

import base64
import ctypes
import logging
from ctypes import wintypes

logger = logging.getLogger(__name__)

PREFIX = "dpapi:"
CRYPTPROTECT_UI_FORBIDDEN = 0x1

# 每个失败的加密/解密场景只告警一次，避免高频读写刷屏
_warned: set[str] = set()


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _is_windows() -> bool:
    return hasattr(ctypes, "WinDLL")


def _warn_once(key: str, message: str) -> None:
    if key in _warned:
        return
    _warned.add(key)
    logger.warning(message)


def _to_blob(data: bytes) -> tuple[_DataBlob, ctypes.Array]:
    """把 bytes 包装成 DATA_BLOB；同时返回底层缓冲区防止被回收。"""
    buffer = ctypes.create_string_buffer(data, len(data))
    blob = _DataBlob()
    blob.cbData = len(data)
    blob.pbData = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))
    return blob, buffer


def _load_crypt32() -> ctypes.WinDLL:
    crypt32 = ctypes.WinDLL("crypt32.dll")
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    return crypt32


def _local_free(pointer: ctypes.POINTER(ctypes.c_char)) -> None:
    try:
        kernel32 = ctypes.WinDLL("kernel32.dll")
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p
        kernel32.LocalFree(ctypes.cast(pointer, ctypes.c_void_p))
    except (OSError, AttributeError):
        pass


def protect_secret(text: str) -> str:
    """把明文加密成 "dpapi:" + base64；空串原样返回。"""
    if not text:
        return text
    if not _is_windows():
        _warn_once(
            "protect-unsupported",
            "当前系统不支持 DPAPI 加密，API Key 将以明文写入设置文件",
        )
        return text

    blob_in, _buffer_in = _to_blob(text.encode("utf-8"))
    blob_out = _DataBlob()
    try:
        crypt32 = _load_crypt32()
        ok = crypt32.CryptProtectData(
            ctypes.byref(blob_in),
            None,
            None,
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(blob_out),
        )
        if not ok:
            raise OSError(ctypes.GetLastError(), "CryptProtectData 调用失败")
        encrypted = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        return PREFIX + base64.b64encode(encrypted).decode("ascii")
    except (OSError, AttributeError) as exc:
        _warn_once("protect-failed", f"API Key 加密失败，将以明文写入设置文件：{exc}")
        return text
    finally:
        if blob_out.pbData:
            _local_free(blob_out.pbData)


def unprotect_secret(value: str) -> str:
    """解密 dpapi: 密文；不以该前缀开头时视为旧明文原样返回。

    解密失败返回空串，让用户重新填写密钥，而不是让整个设置加载失败。
    """
    if not isinstance(value, str) or not value.startswith(PREFIX):
        return value
    if not _is_windows():
        _warn_once(
            "unprotect-unsupported",
            "当前系统不支持 DPAPI 解密，已保存的 API Key 无法读取，请重新填写",
        )
        return ""

    try:
        encrypted = base64.b64decode(value[len(PREFIX):], validate=True)
    except (ValueError, TypeError) as exc:
        _warn_once("unprotect-base64", f"API Key 密文格式无效，请重新填写：{exc}")
        return ""

    blob_in, _buffer_in = _to_blob(encrypted)
    blob_out = _DataBlob()
    try:
        crypt32 = _load_crypt32()
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(blob_in),
            None,
            None,
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(blob_out),
        )
        if not ok:
            raise OSError(ctypes.GetLastError(), "CryptUnprotectData 调用失败")
        plain = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        return plain.decode("utf-8", errors="replace")
    except (OSError, UnicodeDecodeError, AttributeError) as exc:
        _warn_once("unprotect-failed", f"API Key 解密失败，请重新填写：{exc}")
        return ""
    finally:
        if blob_out.pbData:
            _local_free(blob_out.pbData)
