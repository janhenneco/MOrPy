"""Coordinator-based MPI grid execution."""

from __future__ import annotations

import socket
import time
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Iterable, Literal

from .config import MesaConfig
from .options import DefaultsOptions
from .repository import LiveProcessRegistry, RepositoryObserver, Tracker
from .run import launch_model, terminate_run_process, wait_for_model
from .run_types import RunHandle, RunResult, StateTransition
from .grid_run import (
    GridRunItem, GridRunResult, QueuePolicy, RestartPolicy, _cancel_pending_items,
    _cancel_running_item, _cleanup_tracker_after_grid, _collect_run_result,
    _exception_result, _poll_repo_stop_request, _prepare_tracker_for_grid,
    _reconcile_items_with_repository, _should_mark_restart, _summarize,
    _MPI_DB_CHECK_INTERVAL_SECONDS,
)

if TYPE_CHECKING:
    from mpi4py import MPI

Event = tuple[Literal["transition", "started", "finished"],
              StateTransition | RunHandle | RunResult]


@dataclass
class _WorkerObserver:
    events: list[Event] = field(default_factory=list)

    def on_state_transition(self, transition: StateTransition) -> None:
        self.events.append(("transition", transition))

    def on_process_started(self, handle: RunHandle) -> None:
        self.events.append(("started", handle))

    def on_process_finished(self, result: RunResult) -> None:
        self.events.append(("finished", result))

    def take_events(self) -> list[Event]:
        events, self.events = self.events, []
        return events


@dataclass
class _WorkerTracking:
    observer: _WorkerObserver = field(default_factory=_WorkerObserver)
    live_tracker: LiveProcessRegistry = field(default_factory=LiveProcessRegistry)


def _persist_events(tracker: Tracker | None, events: list[Event]) -> None:
    if tracker is None or not events:
        return
    if type(tracker.observer) is RepositoryObserver and tracker.observer.repo is tracker.repo:
        tracker.repo.record_mpi_events(events)
        return
    for kind, value in events:
        if kind == "transition" and isinstance(value, StateTransition):
            tracker.observer.on_state_transition(value)
        elif kind == "started" and isinstance(value, RunHandle):
            tracker.observer.on_process_started(value)
        elif kind == "finished" and isinstance(value, RunResult):
            tracker.observer.on_process_finished(value)
        else:
            raise ValueError(f"Invalid MPI lifecycle event: {kind!r}")


def _worker(
    comm: MPI.Comm, *, sync_before_run: bool, default_options: DefaultsOptions | None,
    config: MesaConfig | None, allow_unknown_options: bool, command_name: str,
    log_file_name: str, capture_output: bool,
) -> None:
    tracking = _WorkerTracking()
    observer = tracking.observer
    while True:
        comm.send(("ready", None), dest=0)
        while True:
            kind, payload = comm.recv(source=0)
            if kind in {"cancel", "stop"}:
                continue  # A control message may arrive after its model has finished.
            break
        if kind == "exit":
            return
        if kind != "work" or not isinstance(payload, GridRunItem):
            raise RuntimeError(f"Unexpected MPI coordinator message: {kind!r}")
        item = payload
        process = None
        try:
            try:
                handle, process = launch_model(
                    model=item.model, env=item.env, sync_before_run=sync_before_run,
                    default_options=default_options, config=config,
                    allow_unknown_options=allow_unknown_options,
                    command_name=command_name, log_file_name=log_file_name,
                    tracker=tracking,
                )
            except Exception as exc:
                result = _exception_result(item, exc, backend="mpi",
                                           command_name=command_name,
                                           sync_before_run=sync_before_run)
                observer.on_process_finished(result)
                comm.send(("finished", (observer.take_events(), result)), dest=0)
                continue

            hostname = socket.gethostname()
            handle.backend = "mpi"
            handle.hostname = hostname
            comm.send(("events", observer.take_events()), dest=0)
            while process.poll() is None:
                if comm.iprobe(source=0):
                    control, details = comm.recv(source=0)
                    if control == "stop":
                        reason = details
                        result = _cancel_running_item(
                            item=item, handle=handle, process=process, backend="mpi",
                            command_name=command_name, sync_before_run=sync_before_run,
                            capture_output=capture_output, tracker=tracking, observer=observer,
                            stop_reason=reason, restart_triggered=_should_mark_restart(reason),
                        )
                        break
                    if control == "cancel":
                        model_id, force, grace_seconds = details
                        if model_id != item.model.model_id:
                            continue
                        terminate_run_process(process, force=force, grace_seconds=grace_seconds)
                        result = wait_for_model(
                            model=item.model, handle=handle, process=process,
                            capture_output=capture_output, tracker=tracking,
                            cancel_requested=True, cancel_reason="Cancelled via cancel_model()",
                        )
                        break
                    raise RuntimeError(f"Unexpected MPI control message: {control!r}")
                time.sleep(0.1)
            else:
                result = _collect_run_result(
                    item=item, handle=handle, process=process, timeout=None,
                    capture_output=capture_output, tracker=tracking, backend="mpi",
                    command_name=command_name, sync_before_run=sync_before_run,
                    observer=observer,
                )
            result.metadata.update(backend="mpi", hostname=hostname)
            comm.send(("finished", (observer.take_events(), result)), dest=0)
        finally:
            if process is not None and process.poll() is None:
                terminate_run_process(process, force=True)


def _run_coordinated_mpi(
    comm: MPI.Comm, items: Iterable[GridRunItem] | None, *, queue_policy: QueuePolicy,
    sync_before_run: bool, default_options: DefaultsOptions | None,
    config: MesaConfig | None, allow_unknown_options: bool, command_name: str,
    log_file_name: str, capture_output: bool, timeout: float | None,
    tracker: Tracker | None, restart_policy: RestartPolicy | None,
) -> GridRunResult:
    from mpi4py import MPI

    rank, size = comm.Get_rank(), comm.Get_size()
    started = time.monotonic()
    if size < 2:
        raise ValueError("The MPI backend requires at least two ranks.")
    if queue_policy != "fifo":
        raise ValueError(f"Unsupported queue_policy: {queue_policy}")
    item_list: list[GridRunItem] = []
    setup_error = None
    claimed = False
    if rank == 0:
        try:
            if items is None:
                raise ValueError("The MPI coordinator requires grid items on rank 0.")
            item_list = list(items)
            if restart_policy is not None and restart_policy.enabled:
                if tracker is None:
                    raise ValueError("restart_policy requires a tracker on rank 0.")
                item_list, _ = _reconcile_items_with_repository(item_list, tracker, restart_policy)
            if tracker is not None:
                tracker.repo.set_mpi_coordinator_active(True)
                claimed = True
            _prepare_tracker_for_grid(tracker, timeout)
        except Exception as exc:
            setup_error = exc
            if claimed and tracker is not None:
                tracker.repo.set_mpi_coordinator_active(False)
    setup_message = comm.bcast(str(setup_error) if setup_error is not None else None, root=0)
    if setup_message is not None:
        if setup_error is not None:
            raise setup_error
        raise RuntimeError(f"MPI coordinator setup failed: {setup_message}")
    if rank != 0:
        _worker(comm, sync_before_run=sync_before_run, default_options=default_options,
                config=config, allow_unknown_options=allow_unknown_options,
                command_name=command_name, log_file_name=log_file_name,
                capture_output=capture_output)
        return _summarize(results=[], total=0, backend="mpi",
                          duration_seconds=time.monotonic() - started)

    pending = deque(item_list)
    results: list[RunResult] = []
    active: dict[int, GridRunItem] = {}
    workers = set(range(1, size))
    control_requests = []
    cancel_sent: set[str] = set()
    stop_sent: set[int] = set()
    stopping = False
    reason = "Cancelled by grid stop request"
    last_check = 0.0
    deadline = started + timeout if timeout is not None else None
    completed = False
    try:
        while workers:
            now = time.monotonic()
            if not stopping and deadline is not None and now >= deadline:
                stopping = True
                reason = f"Grid timeout after {timeout} seconds"
            if tracker is not None and now - last_check >= _MPI_DB_CHECK_INTERVAL_SECONDS:
                requested, stop_reason, last_check = _poll_repo_stop_request(
                    tracker=tracker, timeout=timeout, last_db_check=last_check,
                    db_check_interval_seconds=_MPI_DB_CHECK_INTERVAL_SECONDS,
                    cached_stop_requested=False, cached_stop_reason=None,
                )
                if requested:
                    stopping = True
                    reason = stop_reason or "Cancelled by grid stop request"
                for model_id, force, grace_seconds in tracker.repo.list_mpi_cancel_requests():
                    if model_id in cancel_sent:
                        continue
                    rank_for_model = next((r for r, item in active.items()
                                           if item.model.model_id == model_id), None)
                    if rank_for_model is not None:
                        control_requests.append(comm.isend(
                            ("cancel", (model_id, force, grace_seconds)), dest=rank_for_model))
                        cancel_sent.add(model_id)
                    else:
                        queued = next((item for item in pending
                                       if item.model.model_id == model_id), None)
                        if queued is not None:
                            pending.remove(queued)
                            _cancel_pending_items(
                                deque([queued]), results=results, backend="mpi",
                                command_name=command_name, sync_before_run=sync_before_run,
                                stop_reason="Cancelled via cancel_model()",
                                observer=tracker.observer, restart_triggered=False,
                            )
                        tracker.repo.clear_mpi_cancel_request(model_id)
            if stopping and pending:
                _cancel_pending_items(
                    pending, results=results, backend="mpi", command_name=command_name,
                    sync_before_run=sync_before_run, stop_reason=reason,
                    observer=tracker.observer if tracker else None,
                    restart_triggered=_should_mark_restart(reason),
                )
            if stopping:
                for worker in active:
                    if worker not in stop_sent:
                        control_requests.append(comm.isend(("stop", reason), dest=worker))
                        stop_sent.add(worker)
            if comm.iprobe(source=MPI.ANY_SOURCE):
                status = MPI.Status()
                kind, payload = comm.recv(source=MPI.ANY_SOURCE, status=status)
                worker = status.Get_source()
                if kind == "ready":
                    if stopping or not pending:
                        comm.send(("exit", None), dest=worker)
                        workers.remove(worker)
                    else:
                        item = pending.popleft()
                        active[worker] = item
                        comm.send(("work", item), dest=worker)
                elif kind == "events":
                    _persist_events(tracker, payload)
                elif kind == "finished":
                    events, result = payload
                    _persist_events(tracker, events)
                    results.append(result)
                    item = active.pop(worker)
                    if tracker is not None and item.model.model_id in cancel_sent:
                        tracker.repo.clear_mpi_cancel_request(item.model.model_id)
                        cancel_sent.discard(item.model.model_id)
                else:
                    raise RuntimeError(f"Unexpected MPI worker message: {kind!r}")
            else:
                time.sleep(0.05)
            control_requests = [request for request in control_requests if not request.Test()]
        for request in control_requests:
            request.Wait()
        completed = True
    finally:
        if completed and tracker is not None:
            tracker.repo.set_mpi_coordinator_active(False)
        if completed:
            _cleanup_tracker_after_grid(tracker)
    return _summarize(results=results, total=len(item_list), backend="mpi",
                      duration_seconds=time.monotonic() - started)


def run_coordinated_mpi(
    items: Iterable[GridRunItem] | None, *, queue_policy: QueuePolicy,
    sync_before_run: bool, default_options: DefaultsOptions | None,
    config: MesaConfig | None, allow_unknown_options: bool, command_name: str,
    log_file_name: str, capture_output: bool, timeout: float | None,
    tracker: Tracker | None, restart_policy: RestartPolicy | None,
) -> GridRunResult:
    """Run the MPI grid with rank zero as the sole MPI database owner."""
    try:
        from mpi4py import MPI
    except ImportError as exc:
        raise RuntimeError("run_models_mpi requires mpi4py.") from exc

    comm = MPI.COMM_WORLD.Dup()
    try:
        return _run_coordinated_mpi(
            comm, items, queue_policy=queue_policy, sync_before_run=sync_before_run,
            default_options=default_options, config=config,
            allow_unknown_options=allow_unknown_options, command_name=command_name,
            log_file_name=log_file_name, capture_output=capture_output,
            timeout=timeout, tracker=tracker, restart_policy=restart_policy,
        )
    finally:
        comm.Free()
