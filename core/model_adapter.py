"""Responses API client shared by Chat and Main."""

import asyncio
import json
import os
from urllib.parse import urlsplit

import httpx

from core.task_usage import token_counts


class ModelReply(str):
    """Keep per-response counters attached to their text, even for concurrent requests."""

    def __new__(cls, text, usage=None):
        reply = super().__new__(cls, text)
        reply.usage = token_counts(usage)
        return reply


class ModelError(Exception):
    """A model request failed with a message safe to return to the caller."""


def normalize_model_base_url(endpoint: str) -> str:
    parsed = urlsplit(endpoint)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment
            or any(character.isspace() or ord(character) < 32 for character in endpoint)):
        raise ValueError("Model base URL must be an HTTP(S) URL without credentials, query or fragment")
    if parsed.scheme != "https" and parsed.hostname not in ("127.0.0.1", "::1", "localhost"):
        raise ValueError("The model API must use HTTPS outside localhost")
    # Accessing the port also rejects malformed or out-of-range values.
    if parsed.port == 0:
        raise ValueError("Model base URL port must be positive")
    return endpoint.rstrip("/")


class ResponsesModel:
    def __init__(self, endpoint: str, model: str, api_key: str, *, timeout_seconds: float = 15):
        self.base_url = normalize_model_base_url(endpoint)
        self.endpoint = self.base_url + "/responses"
        self.model = model
        self.has_api_key = bool(api_key)
        self.timeout_seconds = timeout_seconds
        headers = {"Accept": "text/event-stream"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self.client = httpx.AsyncClient(headers=headers, follow_redirects=False, timeout=None)

    @classmethod
    def from_environment(cls):
        endpoint = os.environ.get("PA_MODEL_BASE_URL")
        model = os.environ.get("PA_MODEL_NAME")
        if not endpoint and not model:
            return None
        if not endpoint or not model:
            raise ValueError("PA_MODEL_BASE_URL and PA_MODEL_NAME must be configured together")
        return cls(endpoint, model, os.environ.get("PA_MODEL_API_KEY", ""))

    async def close(self) -> None:
        await self.client.aclose()

    async def list_models(self) -> list[str]:
        try:
            async with asyncio.timeout(self.timeout_seconds):
                async with self.client.stream("GET", self.base_url + "/models",
                                              headers={"Accept": "application/json"}) as response:
                    response.raise_for_status()
                    raw = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(raw) + len(chunk) > 1048576:
                            raise ModelError("Model list is too large")
                        raw.extend(chunk)
            entries = json.loads(raw)["data"]
            if not isinstance(entries, list):
                raise ValueError
            return sorted({item["id"] for item in entries if isinstance(item, dict)
                           and isinstance(item.get("id"), str) and 0 < len(item["id"]) <= 200})[:500]
        except httpx.HTTPStatusError as error:
            raise ModelError(f"Model listing returned HTTP {error.response.status_code}") from None
        except (TimeoutError, httpx.HTTPError, ValueError, KeyError, TypeError):
            raise ModelError("Could not read the provider model list. Enter the model name manually.") from None

    async def ask(self, instructions: str, message: str, *, model_name: str | None = None) -> str:
        payload = {"model": model_name or self.model, "instructions": instructions, "input": message,
                   "stream": True, "store": False}
        chunks = []
        size = 0
        try:
            async with asyncio.timeout(self.timeout_seconds):
                async with self.client.stream("POST", self.endpoint, json=payload) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        if not line.startswith("data: ") or line.strip() == "data: [DONE]":
                            continue
                        event = json.loads(line[6:])
                        if event.get("type") == "response.output_text.delta":
                            delta = event["delta"]
                            if not isinstance(delta, str):
                                raise ModelError("Model provider returned an invalid event stream")
                            size += len(delta)
                            if size > 20000:
                                raise ModelError("Model response is too large")
                            chunks.append(delta)
                        elif event.get("type") == "response.completed":
                            text = "".join(chunks).strip()
                            if text:
                                result = event.get("response")
                                return ModelReply(text, result.get("usage") if isinstance(result, dict) else None)
                            break
                        elif event.get("type") in ("response.failed", "response.incomplete", "error"):
                            break
        except TimeoutError:
            raise ModelError("Model request exceeded its total time limit") from None
        except httpx.HTTPStatusError as error:
            raise ModelError(f"Model provider returned HTTP {error.response.status_code}") from None
        except httpx.ProtocolError:
            raise ModelError("Model connection closed or returned an invalid HTTP response") from None
        except (httpx.HTTPError, httpx.InvalidURL, OSError):
            raise ModelError("Model provider is unreachable or the connection failed") from None
        except (ValueError, KeyError, TypeError, AttributeError):
            raise ModelError("Model provider returned an invalid event stream") from None
        raise ModelError("Model provider did not return a complete answer")
