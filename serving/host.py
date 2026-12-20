"""Process supervision for the opt-in Pounce 0.11.1 production host."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from queue import Empty
from typing import TYPE_CHECKING, Any, Protocol
from uuid import uuid4

import pounce
from pounce import server as pounce_server
from pounce._runtime import WorkerMode, detect_worker_mode
from pounce.supervisor import Supervisor
from pounce.worker import Worker

from serving.admission import ProcessAdmission, deployment_activity_requested, worker_admission

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pounce import ASGIApp, Receive, Scope, Send

    from serving.controller import ServingController


logger = logging.getLogger(__name__)
_watchdog_logger = logging.getLogger("pounce.supervisor")
_OBSERVE_INTERVAL = 3.0
_STARTING, _LISTENING, _RELEASED, _FAILED, _LOST = 0, 1, 2, -1, -2


class _SharedStatus(Protocol):
    value: int


@dataclass(frozen=True, slots=True)
class _Reservation:
    token: str
    status: _SharedStatus

    def mark_failed(self) -> None:
        self.status.value = _FAILED

    def mark_released(self) -> None:
        self.status.value = _RELEASED


class _ListenerStatus:
    """Record Pounce's listener-ready report in this fork's status byte."""

    def __init__(self, queue: Any, status: _SharedStatus) -> None:
        self._queue = queue
        self._status = status

    def put(self, message: tuple[str, int, str | None]) -> None:
        if message[0] == "serving" and self._status.value == _STARTING:
            self._status.value = _LISTENING
        self._queue.put(message)


def _with_admission(
    app: ASGIApp, controller: ServingController, reservation: _Reservation, supervisor: int
) -> ASGIApp:
    async def application(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "pounce.worker.startup":
            await app(scope, receive, send)
            return
        admission = ProcessAdmission(
            controller,
            reservation.token,
            supervisor,
            reservation.mark_failed,
            reservation.mark_released,
        )
        binding = worker_admission.set(admission)
        startup_succeeded = False
        try:
            await app(scope, receive, send)
            startup_succeeded = admission.confirmed
        finally:
            worker_admission.reset(binding)
            if not startup_succeeded:
                reservation.mark_failed()
                try:
                    await asyncio.to_thread(controller.fail)
                except Exception:
                    logger.warning("Could not withdraw failed worker admission")

    return application


class _ServingSupervisor(Supervisor):
    def __init__(self, *args: Any, controller: ServingController, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._controller = controller
        self._reservations: dict[int, _Reservation] = {}
        self._coverage_active = True

    def _fail_coverage(self, reason: str) -> None:
        if self._coverage_active:
            self._coverage_active = False
            logger.warning("Resolve activity coverage withdrawn: %s", reason)
            try:
                self._controller.fail()
            except Exception:
                logger.warning("Could not reach the serving controller to withdraw coverage")

    def _spawn_worker(self, worker_id: int) -> None:
        self._reservations.pop(worker_id, None)
        if self._coverage_active:
            try:
                assert self._fork_ctx is not None
                reservation = _Reservation(uuid4().hex, self._fork_ctx.RawValue("b", _STARTING))
                # Finish the transaction before starting the child. The controller
                # carries its generation across fork with no open PG connection.
                self._controller.reserve(worker_id, reservation.token)
                self._reservations[worker_id] = reservation
            except Exception:
                self._fail_coverage("worker reservation failed")
        try:
            super()._spawn_worker(worker_id)
        except Exception, KeyboardInterrupt:
            self._fail_coverage("worker spawn failed")
            raise

    def _create_worker(self, worker_id: int, socket_index: int):
        worker = super()._create_worker(worker_id, socket_index)
        reservation = self._reservations.get(worker_id)
        if reservation is not None:
            if isinstance(worker, Worker):
                worker._app = _with_admission(
                    worker._app, self._controller, reservation, os.getpid()
                )
                worker._startup_status_queue = _ListenerStatus(
                    self._startup_status_queue, reservation.status
                )
            else:
                self._fail_coverage("worker does not expose the Pounce async lifecycle")
        return worker

    def _observe(self) -> None:
        if not self._coverage_active:
            return
        live = {}
        try:
            for handle in self._handles:
                reservation = self._reservations.get(handle.worker_id)
                if reservation is None:
                    continue
                alive = handle.target.is_alive()
                status = reservation.status.value
                if status == _FAILED:
                    self._fail_coverage("worker admission or final drain could not be confirmed")
                    return
                if alive:
                    if status in (_LISTENING, _RELEASED):
                        live[handle.worker_id] = reservation.token
                elif status in (_STARTING, _LISTENING):
                    # A worker can die after the drain committed and before it
                    # received the result. Require the worker acknowledgement.
                    self._controller.fail()
                    reservation.status.value = _LOST
            self._controller.tick(live)
        except Exception:
            self._fail_coverage("worker reconciliation failed")

    def _watch(self) -> None:
        # Match Pounce's crash restart path while taking observations in the
        # same supervisor thread that forks, with no controller work in flight.
        self._observe()
        next_observation = time.monotonic() + _OBSERVE_INTERVAL
        while not self._shutdown_event.wait(1.0):
            # Initial listener reports are consumed by Pounce's startup barrier.
            # Clear the reports from replacements as well.
            while True:
                try:
                    self._startup_status_queue.get_nowait()
                except Empty:
                    break
            if time.monotonic() >= next_observation:
                self._observe()
                next_observation = time.monotonic() + _OBSERVE_INTERVAL
            for handle in self._handles:
                if self._shutdown_event.is_set():
                    return
                if not handle.target.is_alive():
                    _watchdog_logger.warning(
                        "Worker %d died (exitcode=%s)", handle.worker_id, handle.target.exitcode
                    )
                    self._observe()
                    self._respawn_worker(handle.worker_id)

    def _drain(self) -> None:
        self._observe()
        try:
            super()._drain()
        finally:
            self._observe()

    def graceful_reload(self) -> None:
        # Pounce invokes this from a separate executor thread. Process-mode
        # reload races the watchdog; require a replica handoff for measurement.
        logger.warning("Ignoring SIGHUP for the activity host; restart the deployment to reload")


class _ServingServer(pounce_server.Server):
    def __init__(self, *args: Any, controller: ServingController, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._controller = controller

    def _run_single(self) -> None:
        # The stock single-worker fast path has no independent parent observer.
        self._run_multi(1, detect_worker_mode(), single=True)

    def _run_multi(self, effective_workers: int, mode: WorkerMode, *, single: bool = False) -> None:
        if (
            mode != WorkerMode.PROCESS
            or self._config.worker_mode != "async"
            or self._config.reload
            or self._config.http3_enabled
        ):
            logger.warning(
                "Resolve activity requires Pounce async process workers without reload or HTTP/3"
            )
            try:
                self._controller.fail()
            except Exception:
                logger.warning("Could not reach the serving controller to withdraw coverage")
            if single:
                super()._run_single()
            else:
                super()._run_multi(effective_workers, mode)
            return

        # Pounce's launcher builds its Supervisor internally. Swap only that
        # factory for this blocking launch and retain its bindings and lifespan.
        original = pounce_server.Supervisor
        pounce_server.Supervisor = partial(_ServingSupervisor, controller=self._controller)
        try:
            super()._run_multi(effective_workers, mode)
        finally:
            pounce_server.Supervisor = original


@contextmanager
def activity_host(*, enabled: bool) -> Iterator[None]:
    """Adapt the Server imported by the regular and account launchers."""
    if not enabled or not deployment_activity_requested():
        yield
        return
    database_url = os.environ.get("DATABASE_URL", "").strip()
    evidence = os.environ.get("ORRERY_ACTIVITY_SERVING_EVIDENCE", "").strip()
    if not (database_url and evidence and os.environ.get("REDIS_URL", "").strip()):
        logger.warning("Resolve activity requires PostgreSQL, Redis and a serving evidence path")
        yield
        return
    if pounce.__version__ != "0.11.1":
        logger.warning("Resolve activity host unavailable for this Pounce version")
        yield
        return
    from serving.controller import ServingController

    try:
        controller = ServingController(
            database_url, os.environ["ORRERY_ACTIVITY_DEPLOYMENT"].strip(), Path(evidence)
        )
    except Exception:
        logger.warning("Resolve activity could not initialize the serving controller")
        yield
        return
    original = pounce_server.Server
    pounce_server.Server = partial(_ServingServer, controller=controller)
    try:
        yield
    finally:
        pounce_server.Server = original
