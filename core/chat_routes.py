"""Operator-facing Chat and Responses provider configuration routes."""

import asyncio
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints, ValidationError

from core.chat_model_settings import SettingsUnavailable
from core.model_adapter import ModelError, ResponsesModel, normalize_model_base_url

ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class ChatInput(BaseModel):
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=10000)]
    mode: Literal["answer", "task"] = "answer"
    project_id: ShortText | None = None
    model_name: ShortText | None = None


class ChatProviderInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_url: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2048)]
    api_key: Annotated[SecretStr, Field(max_length=4096)] | None = None


class ChatModelInput(ChatProviderInput):
    model_name: ShortText


class ModelDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: ShortText
    goal: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20000)]


def chat_router(manager, memory, model, chat_settings):
    router = APIRouter()

    def chat_model_view():
        try:
            saved = chat_settings.load()
        except SettingsUnavailable as error:
            raise HTTPException(503, str(error)) from error
        if saved:
            return saved.view()
        if model is not None:
            return {"source": "environment", "base_url": model.base_url,
                    "model_name": model.model, "has_api_key": model.has_api_key}
        return {"source": "unconfigured", "base_url": "", "model_name": "", "has_api_key": False}

    @router.get("/system/chat-model")
    def get_chat_model(response: Response):
        response.headers["Cache-Control"] = "no-store"
        return chat_model_view()

    async def read_chat_settings_body(request, schema):
        payload = bytearray()
        async for chunk in request.stream():
            if len(payload) + len(chunk) > 32768:
                raise HTTPException(413, "Chat model configuration is too large")
            payload.extend(chunk)
        try:
            return schema.model_validate_json(payload)
        except ValidationError:
            raise HTTPException(422, "Enter a valid base URL, model name and optional API Key") from None

    @router.put("/system/chat-model")
    async def set_chat_model(request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        body = await read_chat_settings_body(request, ChatModelInput)
        try:
            key = body.api_key.get_secret_value() if body.api_key is not None else None
            saved = await asyncio.to_thread(chat_settings.save, body.base_url, body.model_name, key)
            return saved.view()
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        except SettingsUnavailable as error:
            raise HTTPException(503, str(error)) from error

    @router.delete("/system/chat-model")
    def clear_chat_model(response: Response):
        response.headers["Cache-Control"] = "no-store"
        try:
            chat_settings.clear()
        except SettingsUnavailable as error:
            raise HTTPException(503, str(error)) from error
        return chat_model_view()

    @router.post("/system/chat-model/models")
    async def discover_chat_models(request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        body = await read_chat_settings_body(request, ChatProviderInput)
        try:
            base = normalize_model_base_url(body.base_url)
            if base.endswith("/responses"):
                raise ValueError
            key = body.api_key.get_secret_value() if body.api_key is not None else None
            if key and any(not 33 <= ord(ch) <= 126 for ch in key):
                raise ValueError
            if key is None:
                saved = await asyncio.to_thread(chat_settings.load)
                if saved and saved.base_url == base:
                    key = saved.api_key
                elif not saved and model is not None and model.base_url == base:
                    return {"models": await model.list_models()}
            adapter = ResponsesModel(base, "", key or "")
            try:
                return {"models": await adapter.list_models()}
            finally:
                await adapter.close()
        except ValueError:
            raise HTTPException(422, "Enter a valid provider base URL and API Key") from None
        except SettingsUnavailable as error:
            raise HTTPException(503, str(error)) from error
        except ModelError as error:
            raise HTTPException(502, str(error)) from error

    async def ask_chat_model(instructions: str, message: str, model_name=None) -> str:
        try:
            saved = await asyncio.to_thread(chat_settings.load)
        except SettingsUnavailable as error:
            raise HTTPException(503, str(error)) from error
        if saved is None:
            if model is None:
                raise HTTPException(503, "Configure the Chat model in Settings")
            return await model.ask(instructions, message, model_name=model_name)
        adapter = ResponsesModel(saved.base_url, saved.model_name, saved.api_key)
        try:
            return await adapter.ask(instructions, message, model_name=model_name)
        finally:
            await adapter.close()

    @router.post("/system/chat-model/test")
    async def test_chat_model(response: Response):
        response.headers["Cache-Control"] = "no-store"
        try:
            await ask_chat_model("Reply briefly with OK.", "PersonalAgent connection check")
        except ModelError as error:
            raise HTTPException(502, str(error)) from error
        return {"status": "ok"}

    @router.post("/chat")
    async def chat(body: ChatInput):
        project_cfg = None
        if body.mode == "task":
            if body.project_id is None or not await asyncio.to_thread(manager.project_exists, body.project_id):
                raise HTTPException(404, "Project not found")
            project_cfg = await asyncio.to_thread(manager.get_project_config, body.project_id)
            if project_cfg is None and model is None:
                raise HTTPException(503, "Configure the host Main model to submit legacy CSV Chat task drafts")
        instructions = "Answer the user's question. You have no tools or repository access."
        if body.mode == "answer":
            prefs = await asyncio.to_thread(memory.search, category="user", limit=10)
            if prefs:
                pref_lines = "; ".join(f"{p['title']}: {p['content']}" for p in prefs)
                instructions += f" Active user preferences: {pref_lines}."
        if body.mode == "task":
            instructions = (
                "Summarize the request as an editable draft. Return only JSON with title and goal. "
                "Preserve the user's requested scope. Do not select a project or invent files or actions."
            )
        try:
            answer = await ask_chat_model(instructions, body.message, body.model_name)
            if body.mode == "answer":
                return {"kind": "answer", "answer": answer}
            draft = ModelDraft.model_validate_json(answer.removeprefix("```json").removesuffix("```").strip())
        except ModelError as error:
            raise HTTPException(502, str(error)) from error
        except ValidationError as error:
            raise HTTPException(502, "Chat model returned an invalid draft") from error
        return {
            "kind": "draft",
            "plan_mode": "editable_dag" if project_cfg is not None else "legacy_model_plan",
            "draft": draft.model_dump() | {
                "project_id": body.project_id, "submission_key": uuid4().hex, "model_plan": True,
            },
        }

    return router
