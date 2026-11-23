"""Tests for SQLite locking behaviour when several processes share one run database.

These mirror the MPI backend, where every rank opens its own connection to runs.db.
"""

import multiprocessing as mp
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import event

from morpy.repository import GridControlState, SQLiteRunRepository
from morpy.run_types import StateTransition


N_PROCESSES = 8
WRITES_PER_PROCESS = 25


def _worker(db_path: str, worker_id: int, error_dir: str) -> None:
    """Interleave writes (state transitions) with polling reads, like an MPI rank.

    Errors are written to a file and signalled through the exit code.
    """
    try:
        repo = SQLiteRunRepository(db_path)
        for i in range(WRITES_PER_PROCESS):
            repo.record_state_transition(
                StateTransition(
                    model_id=f"model-{worker_id}",
                    from_state="draft" if i == 0 else "running",
                    to_state="running",
                    at=datetime.now(timezone.utc),
                )
            )
            repo.get_grid_control_state()
            repo.list_model_rows()
    except Exception as exc:  # pragma: no cover - reported via file + exit code
        Path(error_dir, f"worker_{worker_id}.txt").write_text(f"{type(exc).__name__}: {exc}")
        sys.exit(1)


def test_concurrent_processes_share_database_without_lock_errors(tmp_path):
    db_path = tmp_path / "runs.db"
    error_dir = tmp_path / "errors"
    error_dir.mkdir()
    SQLiteRunRepository(db_path)  # create schema once, like rank 0 does

    ctx = mp.get_context("spawn")
    procs = [ctx.Process(target=_worker, args=(str(db_path), wid, str(error_dir)))
             for wid in range(N_PROCESSES)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=120)

    errors = [f.read_text() for f in sorted(error_dir.iterdir())]
    assert errors == []
    assert all(p.exitcode == 0 for p in procs)

    con = sqlite3.connect(db_path)
    try:
        n_transitions = con.execute("SELECT count(*) FROM state_transitions").fetchone()[0]
        n_models = con.execute("SELECT count(*) FROM models").fetchone()[0]
    finally:
        con.close()
    assert n_transitions == N_PROCESSES * WRITES_PER_PROCESS
    assert n_models == N_PROCESSES


def _capture_statements(engine) -> list[str]:
    statements: list[str] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.strip().upper())

    return statements


def test_writes_begin_immediate_and_reads_deferred(tmp_path):
    repo = SQLiteRunRepository(tmp_path / "runs.db")
    write_sql = _capture_statements(repo.engine)
    read_sql = _capture_statements(repo._read_engine)

    repo.request_grid_stop(reason="test")
    repo.get_grid_control_state()

    assert write_sql[0] == "BEGIN IMMEDIATE"
    assert read_sql[0] == "BEGIN"


def test_control_state_read_does_not_create_row(tmp_path):
    db_path = tmp_path / "runs.db"
    repo = SQLiteRunRepository(db_path)

    assert repo.get_grid_control_state() == GridControlState()
    assert repo.is_grid_stop_requested() is False
    assert repo.get_grid_stop_reason() is None
    assert repo.get_grid_timeout_deadline() is None

    con = sqlite3.connect(db_path)
    try:
        assert con.execute("SELECT count(*) FROM grid_control").fetchone()[0] == 0
    finally:
        con.close()


def test_control_state_round_trip(tmp_path):
    repo = SQLiteRunRepository(tmp_path / "runs.db")

    repo.set_grid_timeout(60.0)
    repo.request_grid_stop(reason="because")
    state = repo.get_grid_control_state()
    assert state.stop_requested is True
    assert state.reason == "because"
    assert state.timeout_deadline_at is not None
    assert state.timeout_deadline_at.tzinfo is not None

    repo.clear_grid_stop_request()
    repo.clear_grid_timeout()
    assert repo.get_grid_control_state() == GridControlState()


def test_busy_timeout_is_configurable(tmp_path):
    repo = SQLiteRunRepository(tmp_path / "runs.db", busy_timeout_seconds=0.1)
    blocker = sqlite3.connect(tmp_path / "runs.db", isolation_level=None)
    try:
        blocker.execute("BEGIN IMMEDIATE")  # hold the write lock
        with pytest.raises(Exception, match="database is locked"):
            repo.request_grid_stop(reason="blocked")
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()
