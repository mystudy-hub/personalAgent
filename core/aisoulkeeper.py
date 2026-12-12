"""Opt-in host client for the AISoulKeeper CLI endpoint."""

import hashlib
import json
import os
import re

import httpx


class CloudMemoryError(RuntimeError):
    pass


class CloudMemoryTimeout(CloudMemoryError):
    pass


class CloudCommandRejected(CloudMemoryError):
    pass


class AISoulKeeper:
    endpoint = "https://aisoulkeeper.com/v1/cli"

    def __init__(self, api_key: str):
        if not api_key.strip():
            raise ValueError("AISoulKeeper API key is required")
        key = api_key.strip()
        if not key.isascii() or any(not 33 <= ord(c) <= 126 for c in key):
            raise ValueError("Invalid PA_AISOULKEEPER_API_KEY format")
        self.headers = {"X-API-Key": key}
        self.account = hashlib.sha256(("personalagent/aisoulkeeper/" + key).encode()).hexdigest()

    @classmethod
    def from_environment(cls):
        key = os.environ.get("PA_AISOULKEEPER_API_KEY", "").strip()
        return cls(key) if key else None

    def command(self, *args: str) -> str:
        try:
            with httpx.stream("POST", self.endpoint, headers=self.headers, json={"args": list(args)},
                              timeout=20, follow_redirects=False) as response:
                response.raise_for_status()
                data = bytearray()
                for chunk in response.iter_bytes(chunk_size=65536):
                    if len(data) + len(chunk) > 8_000_000:
                        raise CloudMemoryError("AISoulKeeper response is too large")
                    data.extend(chunk)
                result = json.loads(data)
        except httpx.HTTPStatusError as error:
            raise CloudMemoryError(f"AISoulKeeper returned HTTP {error.response.status_code}") from None
        except httpx.TimeoutException:
            raise CloudMemoryTimeout("AISoulKeeper did not respond in time") from None
        except (httpx.HTTPError, ValueError, RecursionError):
            raise CloudMemoryError("AISoulKeeper returned no usable response") from None
        if not isinstance(result, dict):
            raise CloudMemoryError("AISoulKeeper response is invalid")
        if result.get("exit_code", 0) != 0 or result.get("ok", True) is not True:
            raise CloudCommandRejected("AISoulKeeper rejected the command")
        if not isinstance(result.get("output"), str):
            raise CloudMemoryError("AISoulKeeper response is missing output")
        if len(result["output"]) > 2_000_000:
            raise CloudMemoryError("AISoulKeeper output is too large")
        if re.search(r"[\ud800-\udfff]", result["output"]):
            raise CloudMemoryError("AISoulKeeper output is invalid")
        return result["output"]

    def login(self) -> str:
        return self.command("login")
