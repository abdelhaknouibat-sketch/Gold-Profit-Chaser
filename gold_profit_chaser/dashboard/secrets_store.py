from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Optional


class SecretStore:
    """Store Telegram credentials with Windows DPAPI; never write plaintext tokens.

    On non-Windows systems credentials may be supplied through environment variables.
    Persistent secret storage is intentionally disabled there rather than falling back
    to an unencrypted file.
    """

    def __init__(self, runtime_dir: Path) -> None:
        self.runtime_dir = runtime_dir
        self.path = runtime_dir / "telegram.dpapi"
        runtime_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _dpapi(data: bytes, decrypt: bool = False) -> bytes:
        if sys.platform != "win32":
            raise RuntimeError("Encrypted credential storage uses Windows DPAPI. On this platform, set GPC_TELEGRAM_BOT_TOKEN and GPC_TELEGRAM_CHAT_ID environment variables.")
        import ctypes
        from ctypes import wintypes

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        blob_ptr = ctypes.POINTER(DATA_BLOB)
        crypt32.CryptProtectData.argtypes = [blob_ptr, wintypes.LPCWSTR, blob_ptr, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, blob_ptr]
        crypt32.CryptProtectData.restype = wintypes.BOOL
        crypt32.CryptUnprotectData.argtypes = [blob_ptr, ctypes.POINTER(wintypes.LPWSTR), blob_ptr, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, blob_ptr]
        crypt32.CryptUnprotectData.restype = wintypes.BOOL
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p
        source = ctypes.create_string_buffer(data)
        in_blob = DATA_BLOB(len(data), ctypes.cast(source, ctypes.POINTER(ctypes.c_byte)))
        out_blob = DATA_BLOB()
        if decrypt:
            ok = crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob))
        else:
            description = ctypes.c_wchar_p("Gold Profit Chaser Telegram credentials")
            ok = crypt32.CryptProtectData(ctypes.byref(in_blob), description, None, None, None, 0, ctypes.byref(out_blob))
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))

    def save(self, token: str, chat_id: str) -> None:
        token, chat_id = token.strip(), chat_id.strip()
        if not token or not chat_id:
            raise ValueError("Both Telegram bot token and chat ID are required.")
        payload = json.dumps({"bot_token": token, "chat_id": chat_id}).encode("utf-8")
        encrypted = self._dpapi(payload)
        fd, tmp_name = tempfile.mkstemp(prefix="telegram-", suffix=".tmp", dir=str(self.runtime_dir))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(encrypted)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.path)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)

    def load(self) -> Optional[dict[str, str]]:
        if self.path.exists() and sys.platform == "win32":
            try:
                payload = json.loads(self._dpapi(self.path.read_bytes(), decrypt=True).decode("utf-8"))
                token, chat_id = str(payload.get("bot_token", "")), str(payload.get("chat_id", ""))
                if token and chat_id:
                    return {"bot_token": token, "chat_id": chat_id}
            except Exception:
                # Do not expose decrypted data or overwrite an unreadable credential file.
                return None
        token = os.environ.get("GPC_TELEGRAM_BOT_TOKEN", "").strip()
        chat_id = os.environ.get("GPC_TELEGRAM_CHAT_ID", "").strip()
        if token and chat_id:
            return {"bot_token": token, "chat_id": chat_id}
        return None

    def configured(self) -> bool:
        return self.load() is not None

    def public_config(self) -> dict[str, object]:
        credentials = self.load()
        return {
            "configured": bool(credentials),
            "chat_id": credentials["chat_id"] if credentials else None,
            "persistent_storage": sys.platform == "win32",
        }
