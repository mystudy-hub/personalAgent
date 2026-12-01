"""Opt-in host client for the AISoulKeeper CLI endpoint."""

import os

import httpx


class CloudMemoryError(RuntimeError):
    pass


class CloudMemoryTimeout(CloudMemoryError):
    pass


class AISoulKeeper:
    endpoint = "https://aisoulkeeper.com/v1/cli"

    def __init__(self, api_key: str):
        if not api_key.strip():
            raise ValueError("AISoulKeeper API key is required")
        self.headers = {"X-API-Key": api_key.strip()}

    @classmethod
    def from_environment(cls):
        key = os.environ.get("PA_AISOULKEEPER_API_KEY", "").strip()
        return cls(key) if key else None

    def command(self, *args: str) -> str:
        try:
            response = httpx.post(self.endpoint, headers=self.headers, json={"args": list(args)},
                                  timeout=20, follow_redirects=False)
            response.raise_for_status()
            result = response.json()
        except httpx.HTTPStatusError as error:
            raise CloudMemoryError(f"AISoulKeeper returned HTTP {error.response.status_code}") from None
        except httpx.TimeoutException:
            raise CloudMemoryTimeout("AISoulKeeper did not respond in time") from None
        except (httpx.HTTPError, ValueError):
            raise CloudMemoryError("AISoulKeeper returned no usable response") from None
        if not isinstance(result, dict) or not isinstance(result.get("output"), str):
            raise CloudMemoryError("AISoulKeeper response is missing output")
        if result.get("exit_code", 0) != 0 or result.get("ok") is False:
            raise CloudMemoryError("AISoulKeeper rejected the command")
        return result["output"]

    def login(self) -> str:
        return self.command("login")
