"""Manage local execution slots that share the host's trusted backend configuration."""

import asyncio
from dataclasses import dataclass, field
from uuid import uuid4

from core.worker_runtime import run_worker


ROLES = ("main", "research", "coding", "review", "simulation", "delivery")
MAX_WORKERS = 16


@dataclass
class WorkerSlot:
    id: str
    roles: frozenset[str]
    project_ids: frozenset[str] | None
    drain: asyncio.Event = field(default_factory=asyncio.Event)

    def view(self):
        return {
            "id": self.id,
            "status": "draining" if self.drain.is_set() else "registered",
            "roles": sorted(self.roles),
            "project_ids": sorted(self.project_ids) if self.project_ids is not None else None,
        }


class WorkerPool:
    def __init__(self, group, manager, signal, **runtime_options):
        self.group = group
        self.manager = manager
        self.signal = signal
        self.options = runtime_options
        self.stop = asyncio.Event()
        self.slots: dict[str, WorkerSlot] = {}

    def register(self, roles=ROLES, project_ids=None):
        if len(self.slots) >= MAX_WORKERS:
            raise ValueError("Local worker capacity reached")
        slot = WorkerSlot(uuid4().hex, frozenset(roles),
                          frozenset(project_ids) if project_ids is not None else None)
        self.slots[slot.id] = slot
        self.group.create_task(self._run(slot))
        return slot.view()

    def drain_worker(self, worker_id):
        slot = self.slots[worker_id]
        slot.drain.set()
        self.signal.notify()
        return slot.view()

    def close(self):
        self.stop.set()
        self.signal.notify()

    async def _run(self, slot):
        try:
            await run_worker(self.manager, self.stop, signal=self.signal, worker_id=slot.id,
                             drain=slot.drain, roles=slot.roles, project_ids=slot.project_ids,
                             **self.options)
        finally:
            self.slots.pop(slot.id, None)
