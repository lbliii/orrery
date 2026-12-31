"""Bind public resolve recording to the lifetime of a serving web worker."""

from __future__ import annotations

import asyncio
import os
import threading
import time
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol
from uuid import uuid4

from chirp.server.workers import resolve_production_workers

from sky.activity import ResolveActivity, _day, _valid_id, read_serving_evidence
from sky.activity_storage import ActivityStorage

if TYPE_CHECKING:
    from collections.abc import Callable

    from catalog.models import ResolveRecord


_ADMISSION_TIMEOUT = 1.0


class WorkerAdmission(Protocol):
    """Trusted controller boundary for a proposed worker incarnation.

    Admission reserves the ID and publishes its evidence membership. Readiness
    follows initialization of the recorder, before the server starts accepting
    requests. The controller still has to observe the actual serving interval.
    A release supplies the drain time covered by the recorder's final checkpoint.
    """

    async def admit(self, worker_id: str) -> bool: ...

    async def ready(self, worker_id: str) -> None: ...

    async def release(self, worker_id: str, drained_at: float) -> None: ...


def explicit_single_worker(requested: int) -> bool:
    """Check the production launch setting, including explicit platform concurrency."""
    resolution = resolve_production_workers(requested)
    return resolution.resolved == 1 and resolution.source in {"explicit", "web_concurrency"}


@dataclass(slots=True)
class _Worker:
    pid: int
    worker_id: str
    activity: ResolveActivity
    admission: WorkerAdmission | None
    active: bool = True


class ActivityWorkers:
    """Resolve an admission client and recorder on each serving loop."""

    def __init__(
        self,
        catalog: Callable[[], tuple[ResolveRecord, ...]],
        *,
        controller: Callable[[], WorkerAdmission | None] = lambda: None,
        static_allowed: Callable[[], bool] = lambda: False,
    ) -> None:
        self._catalog = catalog
        self.controller = controller
        self._static_allowed = static_allowed
        self._local = threading.local()
        self._request_worker: ContextVar[_Worker | None] = ContextVar(
            "resolve_activity_worker", default=None
        )
        self._used_static_ids: dict[str, object] = {}

    def _workers(self) -> dict[asyncio.AbstractEventLoop, _Worker | None]:
        pid = os.getpid()
        if getattr(self._local, "pid", None) != pid:
            self._local.pid = pid
            self._local.workers = {}
        return self._local.workers

    def current(self) -> ResolveActivity | None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # Sync providers and page handlers can run in a pooled thread.
            worker = self._request_worker.get()
        else:
            worker = self._workers().get(loop)
        if worker is not None and worker.active and worker.pid == os.getpid():
            return worker.activity
        return None

    async def bind_request(self, request, next_handler):
        worker = self._workers().get(asyncio.get_running_loop())
        token = self._request_worker.set(worker)
        try:
            return await next_handler(request)
        finally:
            self._request_worker.reset(token)

    async def startup(self) -> None:
        if os.environ.get("ORRERY_PUBLIC_RESOLVE_ACTIVITY") != "1":
            return
        url = os.environ.get("REDIS_URL", "").strip()
        path = os.environ.get("ORRERY_ACTIVITY_SERVING_EVIDENCE", "").strip()
        if not url or not path:
            return

        loop = asyncio.get_running_loop()
        workers = self._workers()
        if loop in workers:
            return
        workers[loop] = None
        storage = None
        activity = None
        try:
            admission = self.controller()
            if admission is None:
                worker_id = os.environ.get("ORRERY_ACTIVITY_WORKER", "").strip()
                if not _valid_id(worker_id) or not self._static_allowed():
                    return
                claim = object()
                if self._used_static_ids.setdefault(worker_id, claim) is not claim:
                    return
            else:
                worker_id = uuid4().hex
                async with asyncio.timeout(_ADMISSION_TIMEOUT):
                    if await admission.admit(worker_id) is not True:
                        return

            evidence_path = Path(path)

            def evidence():
                return read_serving_evidence(evidence_path)

            if worker_id not in (await asyncio.to_thread(evidence)).workers:
                return
            storage = ActivityStorage.connect(url)
            if not await asyncio.to_thread(storage.redis.ping):
                return
            activity = ResolveActivity(storage, self._catalog, evidence, worker_id)
            await activity.startup()
            if activity._started is None or not activity._admitted or activity._uncertain:
                return
            if admission is not None:
                async with asyncio.timeout(_ADMISSION_TIMEOUT):
                    await admission.ready(worker_id)
            workers[loop] = _Worker(os.getpid(), worker_id, activity, admission)
        except Exception:
            # Recording stays unavailable while public requests remain usable.
            return
        finally:
            if workers.get(loop) is None:
                workers.pop(loop, None)
                if activity is not None:
                    with suppress(Exception):
                        await activity.shutdown()
                if storage is not None:
                    with suppress(Exception):
                        storage.redis.close()

    async def shutdown(self) -> None:
        worker = self._workers().pop(asyncio.get_running_loop(), None)
        if worker is None:
            return
        worker.active = False
        drained_at = time.time()
        activity = worker.activity
        # The server has joined request tasks. A shielded flush can still be
        # running after cancellation, and must leave a gap if it missed drain.
        with activity._pending_lock:
            drained = not activity._pending
        try:
            await activity.shutdown()
            day = _day(drained_at)
            if (
                worker.admission is not None
                and drained
                and activity._started is None
                and day not in activity._uncertain
                and activity._watermarks.get(day, -1) >= drained_at
            ):
                async with asyncio.timeout(_ADMISSION_TIMEOUT):
                    await worker.admission.release(worker.worker_id, drained_at)
        except Exception:
            # Missing release evidence leaves the controller's interval uncertain.
            return
        finally:
            with suppress(Exception):
                activity.storage.redis.close()
