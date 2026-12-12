"""Operator-only AISoulKeeper actions. No free-form CLI or destination is exposed."""

from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from core.aisoulkeeper import CloudMemoryError, CloudMemoryTimeout
from core.cloud_memory import CloudAccessDenied, CloudSync, Scope
from core.memory_gateway import MemoryConflict


class ScopeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    category: Literal["user", "project"]
    project_id: str | None = Field(default=None, min_length=1, max_length=200)

    def scope(self):
        return Scope(self.category, self.project_id)


class GrantInput(ScopeInput):
    mode: Literal["off", "manual", "auto"]
    revision: str | None = Field(pattern=r"^[a-f0-9]{32}$")


class TargetInput(ScopeInput):
    memory_id: str | None = Field(default=None, min_length=1, max_length=200)
    remote_ref: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")

    def target(self):
        return {"memory_id": self.memory_id, "remote_ref": self.remote_ref}


class ApplyInput(TargetInput):
    snapshot: str = Field(pattern=r"^[a-f0-9]{64}$")
    decision: Literal["link", "push", "pull"]


class UnlinkInput(ScopeInput):
    remote_ref: str = Field(pattern=r"^[a-f0-9]{32}$")


def cloud_router(sync: CloudSync | None):
    router = APIRouter(prefix="/api/memory/cloud")

    def run(action):
        if sync is None:
            raise HTTPException(503, "AISoulKeeper is not configured")
        try:
            return action(sync)
        except CloudMemoryTimeout as exc:
            raise HTTPException(504, str(exc)) from exc
        except CloudMemoryError as exc:
            raise HTTPException(502, str(exc)) from exc
        except CloudAccessDenied as exc:
            raise HTTPException(403, str(exc)) from exc
        except MemoryConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(404, "Project or memory not found") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.post("/login")
    def login():
        return run(lambda service: {"output": service.cloud.login()})

    @router.post("/status")
    def status(body: ScopeInput):
        return run(lambda service: service.status(body.scope()))

    @router.post("/settings")
    def configure(body: GrantInput):
        return run(lambda service: service.configure(body.scope(), body.mode, body.revision))

    @router.post("/catalog")
    def catalog(body: ScopeInput):
        return run(lambda service: {"refs": service.catalog(body.scope())})

    @router.post("/preview")
    def preview(body: TargetInput):
        return run(lambda service: service.preview(body.scope(), **body.target()))

    @router.post("/apply")
    def apply(body: ApplyInput):
        return run(lambda service: service.apply(body.scope(), body.snapshot, body.decision, **body.target()))

    @router.post("/unlink")
    def unlink(body: UnlinkInput):
        def remove(service):
            scope = body.scope()
            service.unlink(scope, body.remote_ref)
            return service.status(scope)
        return run(remove)

    return router
