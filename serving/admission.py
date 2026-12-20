"""Bind a supervisor reservation to the worker created with it."""

from __future__ import annotations

import asyncio
import os
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from serving.controller import ServingController


def deployment_activity_requested() -> bool:
    return os.environ.get("ORRERY_PUBLIC_RESOLVE_ACTIVITY") == "1" and bool(
        os.environ.get("ORRERY_ACTIVITY_DEPLOYMENT", "").strip()
    )


class ProcessAdmission:
    def __init__(
        self,
        controller: ServingController,
        reservation: str,
        supervisor: int,
        mark_failed: Callable[[], None],
        mark_released: Callable[[], None],
    ) -> None:
        self._controller = controller
        self._reservation = reservation
        self._supervisor = supervisor
        self._mark_failed = mark_failed
        self._mark_released = mark_released
        self.confirmed = False

    async def admit(self, worker_id: str) -> bool:
        if os.getppid() != self._supervisor:
            return False
        return await asyncio.to_thread(self._controller.admit, self._reservation, worker_id)

    async def ready(self, worker_id: str) -> None:
        await asyncio.to_thread(self._controller.ready, self._reservation, worker_id)
        self.confirmed = True

    async def release(self, worker_id: str, drained_at: float) -> None:
        if os.getppid() != self._supervisor:
            return
        try:
            await asyncio.to_thread(
                self._controller.release, self._reservation, worker_id, drained_at
            )
        except asyncio.CancelledError, Exception:
            # The transaction can succeed without an acknowledgement. Let the
            # parent fence it even if the rest of the drain budget is exhausted.
            self._mark_failed()
            raise
        self._mark_released()


worker_admission: ContextVar[ProcessAdmission | None] = ContextVar(
    "serving_admission", default=None
)


def current_admission() -> ProcessAdmission | None:
    return worker_admission.get()
