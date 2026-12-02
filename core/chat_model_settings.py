"""Persist workbench Chat model settings under the Windows service account."""

import ctypes
from ctypes import wintypes
from contextlib import suppress
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock

from core.model_adapter import normalize_model_base_url


class SettingsUnavailable(RuntimeError):
    pass


class _DataBlob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]


def _dpapi(data: bytes, *, decrypt: bool) -> bytes:
    if os.name != "nt":
        raise SettingsUnavailable("Saving a Chat model in the workbench requires Windows")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    operation = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    operation.argtypes = [ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.c_void_p,
                          ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob)]
    operation.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    source_buffer = ctypes.create_string_buffer(data)
    source = _DataBlob(len(data), ctypes.addressof(source_buffer))
    output = _DataBlob()
    try:
        if not operation(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output)):
            raise SettingsUnavailable("Windows could not protect or unlock the saved Chat model configuration")
        return ctypes.string_at(output.data, output.size)
    finally:
        if output.data:
            if decrypt:
                ctypes.memset(output.data, 0, output.size)
            kernel32.LocalFree(output.data)
        if not decrypt:
            ctypes.memset(source.data, 0, source.size)


@dataclass(frozen=True)
class ChatModelConfig:
    base_url: str
    model_name: str
    api_key: str = field(repr=False)

    def view(self) -> dict:
        return {
            "source": "workbench", "base_url": self.base_url,
            "model_name": self.model_name, "has_api_key": bool(self.api_key),
        }


class ChatModelSettings:
    def __init__(self, database: Path):
        self.path = database.with_name(database.name + ".chat-model.dpapi")
        self._lock = RLock()

    def load(self) -> ChatModelConfig | None:
        try:
            with self._lock:
                encrypted = self.path.read_bytes()
            data = json.loads(_dpapi(encrypted, decrypt=True))
            if any(not isinstance(data[name], str) for name in ("base_url", "model_name", "api_key")):
                raise ValueError("Invalid stored Chat model settings")
            return ChatModelConfig(data["base_url"], data["model_name"], data["api_key"])
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError, KeyError):
            raise SettingsUnavailable("Saved Chat model configuration could not be read") from None

    def save(self, base_url: str, model_name: str, api_key: str | None) -> ChatModelConfig:
        base_url = normalize_model_base_url(base_url)
        if base_url.endswith("/responses"):
            raise ValueError("Enter the base URL without the final /responses")
        if api_key is not None and any(not 33 <= ord(character) <= 126 for character in api_key):
            raise ValueError("API Key must contain printable ASCII without spaces")
        with self._lock:
            if api_key is None:
                current = self.load()
                if current and current.api_key and current.base_url != base_url:
                    raise ValueError("Enter a new API Key or clear the saved key when changing the base URL")
                api_key = current.api_key if current else ""
            config = ChatModelConfig(base_url, model_name, api_key)
            payload = _dpapi(json.dumps({
                "base_url": base_url, "model_name": model_name, "api_key": api_key,
            }, ensure_ascii=False).encode(), decrypt=False)
            temporary = None
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with NamedTemporaryFile(dir=self.path.parent, delete=False) as stream:
                    temporary = Path(stream.name)
                    stream.write(payload)
                os.replace(temporary, self.path)
            except OSError:
                raise SettingsUnavailable("Saved Chat model configuration could not be written") from None
            finally:
                if temporary is not None:
                    with suppress(OSError):
                        temporary.unlink(missing_ok=True)
            return config

    def clear(self):
        try:
            with self._lock:
                self.path.unlink(missing_ok=True)
        except OSError:
            raise SettingsUnavailable("Saved Chat model configuration could not be removed") from None
