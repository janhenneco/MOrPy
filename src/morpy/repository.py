"""SQLite-backed persistence and live-process registry for run metadata.

This module provides:

- RunRepository protocol: persistence API consumed by observers/status.
- SQLiteRunRepository: concrete SQLAlchemy + SQLite implementation.
- LiveProcessRegistry: in-memory registry for currently running subprocesses.
- RepositoryObserver: adapter that writes run events into the repository.

Persistence and live process tracking are intentionally separated:
the database stores durable history, while the live registry stores active
Popen handles that cannot be persisted meaningfully.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Iterable, Protocol
import threading

from sqlalchemy import Boolean, DateTime, Float, Integer, String, Text, create_engine, event, inspect, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, aliased, load_only, mapped_column, sessionmaker

from .run_types import RunHandle, RunObserver, RunResult, StateTransition


# How long a connection waits for a lock held by another process before raising
# "database is locked". The sqlite3 default (5 s) is too short when many MPI ranks
# share one database on a network filesystem, where every lock is a network round trip.
DEFAULT_SQLITE_BUSY_TIMEOUT_SECONDS = 120.0


def _make_sqlite_engine(
    db_path: Path, *, begin_statement: str, busy_timeout_seconds: float, read_only: bool = False
) -> Engine:
    """Create an SQLite engine that starts every transaction with `begin_statement`.

    The sqlite3 driver normally decides itself when to emit BEGIN (only before the first
    INSERT/UPDATE/DELETE). That is switched off here so SQLAlchemy's transaction boundaries
    are used, with an explicit BEGIN statement:
    - "BEGIN IMMEDIATE" for writes: the write lock is taken at the start of the transaction,
      waiting up to `busy_timeout_seconds`. Without it, a transaction that reads first and
      writes later can be refused immediately (without waiting) when another process is
      writing, because SQLite cannot upgrade the lock without risking a deadlock.
    - "BEGIN" (deferred) for reads, so readers do not block each other.
    """
    if read_only:
        db_uri = f"{db_path.resolve().as_uri()}?mode=ro"
        engine = create_engine(
            "sqlite://",
            future=True,
            creator=lambda: sqlite3.connect(db_uri, uri=True, timeout=busy_timeout_seconds),
        )
    else:
        engine = create_engine(
            f"sqlite:///{db_path}",
            future=True,
            connect_args={"timeout": busy_timeout_seconds},
        )

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_connection, connection_record) -> None:
        if hasattr(dbapi_connection, "autocommit"):  # Python 3.12+
            dbapi_connection.autocommit = sqlite3.LEGACY_TRANSACTION_CONTROL
        dbapi_connection.isolation_level = None  # driver no longer emits BEGIN itself

    @event.listens_for(engine, "begin")
    def _on_begin(conn) -> None:
        conn.exec_driver_sql(begin_statement)

    return engine


@dataclass(frozen=True)
class GridControlState:
    """Snapshot of the grid control row, read in a single query.

    Attributes:
        stop_requested: True if a grid stop was requested.
        reason: Reason given with the stop request, if any.
        timeout_deadline_at: UTC deadline after which the grid should stop, if a timeout is set.
    """
    stop_requested: bool = False
    reason: str | None = None
    timeout_deadline_at: datetime | None = None


@dataclass(frozen=True)
class StatusRun:
    """Run fields used when constructing a model status."""
    model_name: str
    model_path: Path
    start_time: datetime
    end_time: datetime
    terminal_state: str
    return_code: int
    stderr: str
    metadata: dict[str, str]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _dump_json(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def _load_json_dict(text: str | None) -> dict[str, str]:
    if not text:
        return {}
    loaded = json.loads(text)
    if isinstance(loaded, dict):
        return {str(k): str(v) for k, v in loaded.items()}
    return {}


def _load_json_list(text: str | None) -> list[str]:
    if not text:
        return []
    loaded = json.loads(text)
    if isinstance(loaded, list):
        return [str(v) for v in loaded]
    return []


def _ensure_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)

class Base(DeclarativeBase):
    """Base class that is required for SQL database interaction."""
    pass


class ModelRow(Base):
    """SQL database row for one model."""
    __tablename__ = "models"

    model_id: Mapped[str] = mapped_column(String, primary_key=True)
    model_name: Mapped[str] = mapped_column(String, nullable=False)
    model_path: Mapped[str | None] = mapped_column(String, nullable=True)
    state: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    snapshot_taken_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    file_snapshot_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class RunRow(Base):
    """SQL database row for one run."""
    __tablename__ = "runs"

    run_id: Mapped[str] = mapped_column(String, primary_key=True)
    model_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    model_name: Mapped[str] = mapped_column(String, nullable=False)
    model_path: Mapped[str] = mapped_column(String, nullable=False)
    command_json: Mapped[str] = mapped_column(Text, nullable=False)
    cwd: Mapped[str] = mapped_column(String, nullable=False)
    start_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    success: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    terminal_state: Mapped[str | None] = mapped_column(String, nullable=True)
    return_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    stdout: Mapped[str | None] = mapped_column(Text, nullable=True)
    stderr: Mapped[str | None] = mapped_column(Text, nullable=True)
    sync_performed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    pid: Mapped[int | None] = mapped_column(Integer, nullable=True)
    log_file_name: Mapped[str | None] = mapped_column(String, nullable=True)
    metadata_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class StateTransitionRow(Base):
    """SQL database row for one model state transition."""
    __tablename__ = "state_transitions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    model_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    run_id: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    from_state: Mapped[str] = mapped_column(String, nullable=False)
    to_state: Mapped[str] = mapped_column(String, nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_json: Mapped[str | None] = mapped_column(Text, nullable=True)

class GridControlRow(Base):
    """Single-row control table for project-scoped grid stop requests."""
    __tablename__ = "grid_control"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    stop_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    timeout_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    timeout_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    timeout_deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MPICoordinatorRow(Base):
    """Persistent marker for coordinator-owned process control."""
    __tablename__ = "mpi_coordinator"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class MPICancelRequestRow(Base):
    __tablename__ = "mpi_cancel_requests"

    model_id: Mapped[str] = mapped_column(String, primary_key=True)
    force: Mapped[bool] = mapped_column(Boolean, nullable=False)
    grace_seconds: Mapped[float] = mapped_column(Float, nullable=False)


class RunRepository(Protocol):
    def upsert_model(self, model) -> None: ...
    def record_state_transition(self, transition: StateTransition) -> None: ...
    def record_run_started(self, handle: RunHandle) -> None: ...
    def record_run_finished(self, result: RunResult) -> None: ...
    def list_recent_runs(self, *, limit: int = 100) -> list[RunResult]: ...
    def get_model_run_history(self, model_id: str) -> list[RunResult]: ...
    def get_model_row(self, model_id: str) -> ModelRow | None: ...
    def list_model_rows(self) -> list[ModelRow]: ...
    def list_status_records(self) -> list[tuple[ModelRow, StatusRun | None, StateTransition | None]]: ...
    def get_latest_run(self, model_id: str) -> RunResult | None: ...
    def get_latest_transition(self, model_id: str) -> StateTransition | None: ...
    def ensure_grid_control_row(self) -> None: ...
    def request_grid_stop(self, *, reason: str | None = None) -> None: ...
    def clear_grid_stop_request(self) -> None: ...
    def is_grid_stop_requested(self) -> bool: ...
    def set_grid_timeout(self, timeout_seconds: float) -> None: ...
    def clear_grid_timeout(self) -> None: ...
    def get_grid_timeout_deadline(self) -> datetime | None: ...
    def get_grid_stop_reason(self) -> str | None: ...
    def get_grid_control_state(self) -> GridControlState: ...


class SQLiteRunRepository:
    """SQLite-backed implementation of RunRepository using SQLAlchemy.
    
    Responsibilities:
        Create schema on first use.
        Upsert current model snapshot records.
        Append state transition events.
        Record run start and terminal run results.
        Rehydrate RunResult and StateTransition read models from rows.
    
    Notes:
        JSON-like fields are serialized to compact JSON text for SQLite storage.
        Timestamp columns are stored as timezone-aware datetimes.
        Writes are transaction-scoped using SessionLocal.begin() and start with
        BEGIN IMMEDIATE; reads use a separate engine with deferred transactions.
        Several processes (e.g. MPI ranks) can safely share one database file, as long
        as the filesystem supports coherent file locking (e.g. Lustre mounted with `flock`).
        Do not use WAL journal mode on network filesystems.
    """
    def __init__(
        self,
        db_path: str | Path,
        *,
        busy_timeout_seconds: float = DEFAULT_SQLITE_BUSY_TIMEOUT_SECONDS,
        existing_for_status: bool = False,
    ) -> None:
        """
        Args:
            db_path: Path to the SQLite database file.
            busy_timeout_seconds: How long to wait for a lock held by another process
                before raising "database is locked".
            existing_for_status: Open an existing database for status without creating schema.
        """
        self.db_path = Path(db_path)
        if existing_for_status and not self.db_path.is_file():
            raise FileNotFoundError(f"Status database not found: {self.db_path}")
        # Writes: take the write lock up front (BEGIN IMMEDIATE).
        self.engine = _make_sqlite_engine(
            self.db_path, begin_statement="BEGIN IMMEDIATE", busy_timeout_seconds=busy_timeout_seconds
        )
        self.SessionLocal = sessionmaker(self.engine, expire_on_commit=False, class_=Session)
        # Reads: deferred transactions, so concurrent readers do not serialise.
        self._read_engine = _make_sqlite_engine(
            self.db_path, begin_statement="BEGIN", busy_timeout_seconds=busy_timeout_seconds,
            read_only=existing_for_status,
        )
        self._ReadSession = sessionmaker(self._read_engine, expire_on_commit=False, class_=Session)
        if existing_for_status:
            required = {"models", "runs", "state_transitions"}
            missing = required - set(inspect(self._read_engine).get_table_names())
            if missing:
                raise ValueError(f"Status database is missing required tables: {', '.join(sorted(missing))}")
        else:
            Base.metadata.create_all(self.engine)

    @staticmethod
    def _upsert_model_in_session(session: Session, model) -> None:
        row = session.get(ModelRow, model.model_id)
        if row is None:
            row = ModelRow(model_id=model.model_id, model_name=model.name)
            session.add(row)

        row.model_name = model.name
        row.model_path = str(model.model_path) if model.model_path is not None else None
        row.state = model.state.value if getattr(model, "state", None) is not None else None
        row.created_at = getattr(model, "created_at", None)
        row.started_at = getattr(model, "started_at", None)
        row.updated_at = getattr(model, "updated_at", None)
        row.finished_at = getattr(model, "finished_at", None)
        row.snapshot_taken_at = getattr(model, "snapshot_taken_at", None)
        row.file_snapshot_json = _dump_json(getattr(model, "file_snapshot", {}))

    def upsert_model(self, model) -> None:
        with self.SessionLocal.begin() as session:
            self._upsert_model_in_session(session, model)

    def add_models_to_repo(self, models) -> None:
        with self.SessionLocal.begin() as session:
            for model in models:
                self._upsert_model_in_session(session, model)

    def set_mpi_coordinator_active(self, active: bool) -> None:
        with self.SessionLocal.begin() as session:
            row = session.get(MPICoordinatorRow, 1)
            if row is None:
                row = MPICoordinatorRow(id=1, active=active)
                session.add(row)
            else:
                if active and row.active:
                    raise RuntimeError(
                        "An MPI coordinator is already marked active. Verify that the previous "
                        "job and its model processes have stopped before clearing the marker."
                    )
                row.active = active
            if not active:
                for request in session.scalars(select(MPICancelRequestRow)):
                    session.delete(request)

    def is_mpi_coordinator_active(self) -> bool:
        with self._ReadSession() as session:
            row = session.get(MPICoordinatorRow, 1)
            return bool(row and row.active)

    def request_mpi_cancel(self, model_id: str, *, force: bool, grace_seconds: float) -> None:
        with self.SessionLocal.begin() as session:
            coordinator = session.get(MPICoordinatorRow, 1)
            if coordinator is None or not coordinator.active:
                raise RuntimeError("The MPI coordinator is not active.")
            model = session.get(ModelRow, model_id)
            if model is None or (model.state or "").lower() not in {"running", "preparing", "queued"}:
                raise ValueError(f"Model {model_id!r} is not active.")
            request = session.get(MPICancelRequestRow, model_id)
            if request is None:
                session.add(MPICancelRequestRow(model_id=model_id, force=force, grace_seconds=grace_seconds))
            else:
                request.force = force
                request.grace_seconds = grace_seconds

    def list_mpi_cancel_requests(self) -> list[tuple[str, bool, float]]:
        with self._ReadSession() as session:
            return [(row.model_id, row.force, row.grace_seconds)
                    for row in session.scalars(select(MPICancelRequestRow))]

    def clear_mpi_cancel_request(self, model_id: str) -> None:
        with self.SessionLocal.begin() as session:
            request = session.get(MPICancelRequestRow, model_id)
            if request is not None:
                session.delete(request)

    @staticmethod
    def _get_or_create_control_row(session: Session) -> GridControlRow:
        """Return the grid control row, creating it inside the current write transaction."""
        row = session.get(GridControlRow, 1)
        if row is None:
            row = GridControlRow(
                id=1,
                stop_requested=False,
                requested_at=None,
                reason=None,
            )
            session.add(row)
        return row

    def ensure_grid_control_row(self) -> None:
        with self.SessionLocal.begin() as session:
            self._get_or_create_control_row(session)

    def clear_grid_stop_request(self) -> None:
        with self.SessionLocal.begin() as session:
            row = self._get_or_create_control_row(session)
            row.stop_requested = False
            row.requested_at = None
            row.reason = None

    def is_grid_stop_requested(self) -> bool:
        return self.get_grid_control_state().stop_requested

    def set_grid_timeout(self, timeout_seconds: float) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be > 0")
        with self.SessionLocal.begin() as session:
            row = self._get_or_create_control_row(session)
            now = _utc_now()
            row.timeout_seconds = float(timeout_seconds)
            row.timeout_started_at = now
            row.timeout_deadline_at = now + timedelta(seconds=float(timeout_seconds))

    def request_grid_stop(self, *, reason: str | None = None) -> None:
        with self.SessionLocal.begin() as session:
            row = self._get_or_create_control_row(session)
            row.stop_requested = True
            row.requested_at = _utc_now()
            row.reason = reason

    def clear_grid_timeout(self) -> None:
        with self.SessionLocal.begin() as session:
            row = self._get_or_create_control_row(session)
            row.timeout_seconds = None
            row.timeout_started_at = None
            row.timeout_deadline_at = None

    def get_grid_control_state(self) -> GridControlState:
        """Read stop flag, stop reason and timeout deadline in one query (read-only).

        A missing control row reads as "no stop requested, no timeout".
        """
        with self._ReadSession() as session:
            row = session.get(GridControlRow, 1)
            if row is None:
                return GridControlState()
            return GridControlState(
                stop_requested=bool(row.stop_requested),
                reason=row.reason,
                timeout_deadline_at=_ensure_utc(row.timeout_deadline_at),
            )

    def get_grid_timeout_deadline(self) -> datetime | None:
        return self.get_grid_control_state().timeout_deadline_at

    def get_grid_stop_reason(self) -> str | None:
        return self.get_grid_control_state().reason

    def record_state_transition(self, transition: StateTransition) -> None:
        with self.SessionLocal.begin() as session:
            self._record_state_transition(session, transition)

    @staticmethod
    def _record_state_transition(session: Session, transition: StateTransition) -> None:
        session.add(
            StateTransitionRow(
                model_id=transition.model_id,
                run_id=transition.run_id,
                from_state=transition.from_state,
                to_state=transition.to_state,
                at=transition.at,
                reason=transition.reason,
                metadata_json=_dump_json(transition.metadata),
            )
        )

        row = session.get(ModelRow, transition.model_id)
        if row is None:
            row = ModelRow(model_id=transition.model_id, model_name=transition.model_id)
            session.add(row)

        row.state = transition.to_state
        row.updated_at = transition.at
        if transition.to_state == "running" and row.started_at is None:
            row.started_at = transition.at
        if transition.to_state in {"completed", "failed", "cancelled"}:
            row.finished_at = transition.at

    def record_run_started(self, handle: RunHandle) -> None:
        with self.SessionLocal.begin() as session:
            self._record_run_started(session, handle)

    @staticmethod
    def _record_run_started(session: Session, handle: RunHandle) -> None:
        row = session.get(RunRow, handle.run_id)
        if row is None:
            row = RunRow(
                run_id=handle.run_id,
                model_id=handle.model_id,
                model_name=handle.model_name,
                model_path=str(handle.model_path),
                command_json=_dump_json(handle.command),
                cwd=str(handle.cwd),
                start_time=handle.start_time,
                pid=handle.pid,
                log_file_name=handle.log_file_name,
                metadata_json=_dump_json({
                    "run_id": handle.run_id,
                    "pid": str(handle.pid),
                    **({"backend": handle.backend} if handle.backend else {}),
                    **({"hostname": handle.hostname} if handle.hostname else {}),
                }),
            )
            session.add(row)
        else:
            row.model_id = handle.model_id
            row.model_name = handle.model_name
            row.model_path = str(handle.model_path)
            row.command_json = _dump_json(handle.command)
            row.cwd = str(handle.cwd)
            row.start_time = handle.start_time
            row.pid = handle.pid
            row.log_file_name = handle.log_file_name

        model_row = session.get(ModelRow, handle.model_id)
        if model_row is None:
            model_row = ModelRow(model_id=handle.model_id, model_name=handle.model_name)
            session.add(model_row)

        model_row.model_name = handle.model_name
        model_row.model_path = str(handle.model_path)
        model_row.state = "running"
        model_row.started_at = handle.start_time if model_row.started_at is None else model_row.started_at
        model_row.updated_at = handle.start_time

    def record_run_finished(self, result: RunResult) -> None:
        with self.SessionLocal.begin() as session:
            self._record_run_finished(session, result)

    @staticmethod
    def _record_run_finished(session: Session, result: RunResult) -> None:
        run_id = result.metadata.get("run_id")
        row = session.get(RunRow, run_id) if run_id else None
        if row is None:
            row = RunRow(
                run_id=run_id or f"{result.model_id}:{result.start_time.isoformat()}",
                model_id=result.model_id,
                model_name=result.model_name,
                model_path=str(result.model_path),
                command_json=_dump_json(result.command),
                cwd=str(result.cwd),
                start_time=result.start_time,
            )
            session.add(row)

        row.model_id = result.model_id
        row.model_name = result.model_name
        row.model_path = str(result.model_path)
        row.command_json = _dump_json(result.command)
        row.cwd = str(result.cwd)
        row.start_time = result.start_time
        row.end_time = result.end_time
        row.success = result.success
        row.terminal_state = result.terminal_state
        row.return_code = result.return_code
        row.duration_seconds = result.duration_seconds
        row.stdout = result.stdout
        row.stderr = result.stderr
        row.sync_performed = result.sync_performed
        if "pid" in result.metadata:
            try:
                row.pid = int(result.metadata["pid"])
            except ValueError:
                row.pid = None
        row.metadata_json = _dump_json(result.metadata)

        model_row = session.get(ModelRow, result.model_id)
        if model_row is not None:
            model_row.state = result.terminal_state
            model_row.updated_at = result.end_time
            model_row.finished_at = result.end_time
            if model_row.started_at is None:
                model_row.started_at = result.start_time

    def record_mpi_events(self, events: Iterable[tuple[str, StateTransition | RunHandle | RunResult]]) -> None:
        """Persist a worker's ordered lifecycle events in one transaction."""
        with self.SessionLocal.begin() as session:
            for kind, value in events:
                if kind == "transition" and isinstance(value, StateTransition):
                    self._record_state_transition(session, value)
                elif kind == "started" and isinstance(value, RunHandle):
                    self._record_run_started(session, value)
                elif kind == "finished" and isinstance(value, RunResult):
                    self._record_run_finished(session, value)
                else:
                    raise ValueError(f"Invalid MPI lifecycle event: {kind!r}")

    def list_recent_runs(self, *, limit: int = 100) -> list[RunResult]:
        with self._ReadSession() as session:
            stmt = select(RunRow).order_by(RunRow.start_time.desc()).limit(limit)
            return [self._row_to_run_result(row) for row in session.scalars(stmt)]

    def get_model_run_history(self, model_id: str) -> list[RunResult]:
        with self._ReadSession() as session:
            stmt = (
                select(RunRow)
                .where(RunRow.model_id == model_id)
                .order_by(RunRow.start_time.desc())
            )
            return [self._row_to_run_result(row) for row in session.scalars(stmt)]

    def get_model_row(self, model_id: str) -> ModelRow | None:
        with self._ReadSession() as session:
            return session.get(ModelRow, model_id)

    def list_model_rows(self) -> list[ModelRow]:
        with self._ReadSession() as session:
            stmt = select(ModelRow).order_by(ModelRow.model_name.asc())
            return list(session.scalars(stmt))

    def list_status_records(self) -> list[tuple[ModelRow, StatusRun | None, StateTransition | None]]:
        """Read model status inputs in one snapshot, without captured stdout."""
        run = aliased(RunRow)
        transition = aliased(StateTransitionRow)
        latest_run_id = (
            select(RunRow.run_id).where(RunRow.model_id == ModelRow.model_id)
            .order_by(RunRow.start_time.desc()).limit(1).correlate(ModelRow).scalar_subquery()
        )
        latest_transition_id = (
            select(StateTransitionRow.id).where(StateTransitionRow.model_id == ModelRow.model_id)
            .order_by(StateTransitionRow.at.desc(), StateTransitionRow.id.desc())
            .limit(1).correlate(ModelRow).scalar_subquery()
        )
        stmt = (
            select(ModelRow, run, transition)
            .select_from(ModelRow)
            .outerjoin_from(ModelRow, run, run.run_id == latest_run_id)
            .outerjoin_from(ModelRow, transition, transition.id == latest_transition_id)
            .options(
                load_only(ModelRow.model_id, ModelRow.model_name, ModelRow.model_path, ModelRow.state,
                          ModelRow.started_at, ModelRow.updated_at, ModelRow.finished_at),
                load_only(run.run_id, run.model_name, run.model_path, run.start_time, run.end_time,
                          run.terminal_state, run.return_code, run.stderr, run.metadata_json),
            )
        )
        with self._ReadSession() as session:
            records = []
            for model_row, run_row, transition_row in session.execute(stmt):
                result = None
                if run_row is not None:
                    start_time = _ensure_utc(run_row.start_time) or _utc_now()
                    result = StatusRun(
                        model_name=run_row.model_name, model_path=Path(run_row.model_path),
                        start_time=start_time, end_time=_ensure_utc(run_row.end_time) or start_time,
                        terminal_state=run_row.terminal_state or "failed",
                        return_code=run_row.return_code if run_row.return_code is not None else 1,
                        stderr=run_row.stderr or "", metadata=_load_json_dict(run_row.metadata_json),
                    )
                latest_transition = self._row_to_transition(transition_row) if transition_row else None
                records.append((model_row, result, latest_transition))
            return records

    def get_latest_run(self, model_id: str) -> RunResult | None:
        with self._ReadSession() as session:
            stmt = (
                select(RunRow)
                .where(RunRow.model_id == model_id)
                .order_by(RunRow.start_time.desc())
                .limit(1)
            )
            row = session.scalars(stmt).first()
            return self._row_to_run_result(row) if row is not None else None

    def get_latest_transition(self, model_id: str) -> StateTransition | None:
        with self._ReadSession() as session:
            stmt = (
                select(StateTransitionRow)
                .where(StateTransitionRow.model_id == model_id)
                .order_by(StateTransitionRow.at.desc(), StateTransitionRow.id.desc())
                .limit(1)
            )
            row = session.scalars(stmt).first()
            if row is None:
                return None
            return self._row_to_transition(row)

    @staticmethod
    def _row_to_transition(row: StateTransitionRow) -> StateTransition:
        return StateTransition(
            model_id=row.model_id, from_state=row.from_state, to_state=row.to_state,
            at=_ensure_utc(row.at) or _utc_now(), reason=row.reason, run_id=row.run_id,
            metadata=_load_json_dict(row.metadata_json),
        )

    def _row_to_run_result(self, row: RunRow) -> RunResult:
        return RunResult(
            success=bool(row.success) if row.success is not None else False,
            terminal_state=row.terminal_state or "failed",
            return_code=row.return_code if row.return_code is not None else 1,
            duration_seconds=row.duration_seconds if row.duration_seconds is not None else 0.0,
            model_id=row.model_id,
            model_name=row.model_name,
            model_path=Path(row.model_path),
            command=_load_json_list(row.command_json),
            cwd=Path(row.cwd),
            start_time=_ensure_utc(row.start_time) or _utc_now(),
            end_time=_ensure_utc(row.end_time) or _ensure_utc(row.start_time) or _utc_now(),
            stdout=row.stdout or "",
            stderr=row.stderr or "",
            sync_performed=bool(row.sync_performed) if row.sync_performed is not None else False,
            metadata=_load_json_dict(row.metadata_json),
        )


@dataclass
class LiveProcessEntry:
    handle: RunHandle
    process: subprocess.Popen
    registered_at: datetime = field(default_factory=_utc_now)


class LiveProcessRegistry:
    """In-memory registry of currently running subprocesses by model_id.

    This registry is the real-time companion to SQLite history:

        - register stores a launched process with its RunHandle.
        - get returns None if unknown or if the process already exited.
        - list_running_model_ids returns only currently alive processes.
        - terminate supports graceful shutdown with optional force-kill fallback.
        
    Lifecycle behavior:
        - Stale entries are pruned lazily during lookups.
        - Registry content is process-local and not durable.
    """

    def __init__(self) -> None:
        self._entries: dict[str, LiveProcessEntry] = {}
        self._lock = threading.RLock()

    def register(self, handle: RunHandle, process: subprocess.Popen) -> None:
        with self._lock:
            self._entries[handle.model_id] = LiveProcessEntry(handle=handle, process=process)

    def unregister(self, model_id: str) -> None:
        with self._lock:
            self._entries.pop(model_id, None)

    def get(self, model_id: str) -> LiveProcessEntry | None:
        with self._lock:
            entry = self._entries.get(model_id)
            if entry is None:
                return None
            if entry.process.poll() is not None:
                self._entries.pop(model_id, None)
                return None
            return entry

    def is_running(self, model_id: str) -> bool:
        return self.get(model_id) is not None

    def list_running_model_ids(self) -> list[str]:
        with self._lock:
            model_ids: list[str] = []
            for model_id in list(self._entries.keys()):
                if self.get(model_id) is not None:
                    model_ids.append(model_id)
            return model_ids

    def terminate(self, model_id: str, *, force: bool = False, grace_seconds: float = 3.0) -> bool:
        entry = self.get(model_id)
        if entry is None:
            return False

        if force:
            entry.process.kill()
            entry.process.wait()
            self.unregister(model_id)
            return True

        entry.process.terminate()
        try:
            entry.process.wait(timeout=grace_seconds)
        except subprocess.TimeoutExpired:
            entry.process.kill()
            entry.process.wait()

        self.unregister(model_id)
        return True


class RepositoryObserver:
    """Observer adapter that persists run lifecycle events.

    This class implements the RunObserver callback shape and delegates each event
    to a RunRepository implementation:

        on_state_transition -> record_state_transition
        on_process_started -> record_run_started
        on_process_finished -> record_run_finished
    
    Use this observer when running models so status queries can reconstruct
    current and historical state from repository data.
    """

    def __init__(self, repo: RunRepository) -> None:
        self.repo = repo

    def on_state_transition(self, transition: StateTransition) -> None:
        self.repo.record_state_transition(transition)

    def on_process_started(self, handle: RunHandle) -> None:
        self.repo.record_run_started(handle)

    def on_process_finished(self, result: RunResult) -> None:
        self.repo.record_run_finished(result)


class RunTracking(Protocol):
    @property
    def observer(self) -> RunObserver: ...

    @property
    def live_tracker(self) -> LiveProcessRegistry: ...


@dataclass
class Tracker:
    """Tracker object that holds the SQL repository (SQLiteRunRepository)
    instance that keeps track of the running models, the 
    live_tracker (LiveProcessRegistry) that tracks additional in-memory
    information about the models (only available if initiated in same Python
    session) and the observer object (RunObserver) that registers state changes.

    Attributes:
        repo: SQLiteRunRepository object
        live_tracker: LiveProcessRegistry object
        overver: RunObserver object
    """
    repo: SQLiteRunRepository
    live_tracker: LiveProcessRegistry
    observer: RepositoryObserver

    @classmethod
    def create(cls, db_path: str | Path, *, existing_for_status: bool = False) -> "Tracker":
        """Method to initialise the Tracker object. 

        Args:
            db_path: Path to the location where the SQL database file
            should be written to.
            existing_for_status: Open an existing database without creating its schema.
        """
        repo = SQLiteRunRepository(db_path=db_path, existing_for_status=existing_for_status)
        return cls(
            repo = repo,
            observer = RepositoryObserver(repo),
            live_tracker = LiveProcessRegistry()
        )

# class ModelRepository(SQLiteRunRepository):
#     """Repository to keep track of initiated, running, and
#     finished MESA models written on the disk as a SQL database
#     file for persistence.

#     This class is a wrapper for the internally used 
#     SQLiteRunRepository class.

#     When a RepositoryObserver is active, changed to the state 
#     (running, completed, ...) of models will be recorded in the
#     repository.

#     Since the repository is persistent, re-initialising the same
#     SQL database file (db_path) will append new models. To create
#     a completely new database file (e.g. when you rerun a grid
#     because sonething was wrong with the models and you don't
#     want to keep info about the old models), simply remove the 
#     database file:
#     ```
#     if DB_PATH.exists():
#         DB_PATH.unlink()
#     ```
#     if DB_PATH is a pathlib.Path object, or
#     ```
#     if os.path.exists(DB_PATH):
#         os.unlink(DB_PATH)
#     ```
#     if DB_PATH is a regular string. 
#     DB_PATH holds the location of the SQL database file passed
#     to ModelRepo(db_path=DB_PATH).

#     Usage:
#     ```
#     repo = ModelRepository(db_path=DB_PATH)
#     ```
#     (Call before model/grid launch/run calls.)
#     """
#     pass

# class LiveModelTracker(LiveProcessRegistry):
#     """Live tracker for currently running models.

#     This object tracks live process handles for model objects 
#     currently in the RAM and loses its function if the 
#     Python session is closed.

#     It should be run alongside any model or grid launch/run 
#     functions.

#     This class is a wrapper for the internally used
#     LiveProcessRegistry class.

#     Usage:
#     ```
#     live_tracker = LiveModelTracker()
#     ```
#     (Call before model/grid launch/run calls.)
#     """
#     pass

# class ModelObserver(RepositoryObserver):
#     """An observer that detects and records the lifecycles of 
#     model runs in the model repository (the SQL database file).

#     This class is a wrapper for the internally used
#     RepositoryObserver class.


#     Usage:
#     ```
#     observer = ModelObserver(repo=repo)
#     ```
#     with repo a ModelRepository object.
#     (Call before model/grid launch/run calls.)
#     """
#     pass