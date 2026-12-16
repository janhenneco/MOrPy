import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import event

from morpy import cli, repository, status
from morpy.repository import SQLiteRunRepository, Tracker
from morpy.run_types import RunHandle, RunResult, StateTransition
from morpy.status import _resolve_model_status, grid_status


def test_status_cli_reads_while_another_connection_holds_write_lock(tmp_path, monkeypatch):
    db_path = tmp_path / "runs.db"
    SQLiteRunRepository(db_path)
    blocker = sqlite3.connect(db_path, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        original = repository._make_sqlite_engine

        def engine_with_short_timeout(*args, **kwargs):
            kwargs["busy_timeout_seconds"] = 0.1
            return original(*args, **kwargs)

        monkeypatch.setattr(repository, "_make_sqlite_engine", engine_with_short_timeout)
        monkeypatch.setattr(cli, "print_grid_status", lambda tracker, **kwargs: grid_status(tracker))
        monkeypatch.setattr(sys, "argv", ["morpy_status", str(tmp_path), "runs.db", "10"])
        cli.main_status()
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()


def test_status_open_missing_or_invalid_database_does_not_create_schema(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "print_grid_status", lambda tracker, **kwargs: grid_status(tracker))
    monkeypatch.setattr(sys, "argv", ["morpy_status", str(tmp_path), "missing.db", "10"])
    with pytest.raises(FileNotFoundError):
        cli.main_status()
    assert not (tmp_path / "missing.db").exists()

    invalid = tmp_path / "invalid.db"
    with sqlite3.connect(invalid):
        pass
    monkeypatch.setattr(sys, "argv", ["morpy_status", str(tmp_path), "invalid.db", "10"])
    with pytest.raises((ValueError, RuntimeError), match="schema|table"):
        cli.main_status()
    with sqlite3.connect(invalid) as conn:
        assert conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == []


def test_status_open_handles_special_characters_in_path(tmp_path):
    path = tmp_path / "run #1?.db"
    original = tmp_path / "runs.db"
    SQLiteRunRepository(original)
    original.rename(path)
    tracker = Tracker.create(path, existing_for_status=True)
    assert grid_status(tracker) == []


def test_bulk_status_matches_individual_lookups_and_uses_one_query(tmp_path):
    tracker = Tracker.create(tmp_path / "runs.db")
    repo = tracker.repo
    now = datetime.now(timezone.utc)
    for model_id in ("draft", "active", "done", "transition-only"):
        repo.upsert_model(SimpleNamespace(
            model_id=model_id, name=model_id, model_path=tmp_path / model_id,
            state=None, file_snapshot={},
        ))
    repo.record_state_transition(StateTransition(
        model_id="transition-only", from_state="draft", to_state="queued",
        at=now, run_id="transition-run",
    ))
    for model_id in ("active", "done"):
        handle = RunHandle(
            run_id=f"run-{model_id}", model_id=model_id, model_name=f"run {model_id}",
            model_path=tmp_path / model_id, command=["rn"], cwd=tmp_path,
            start_time=now, pid=123, log_file_name="log.out", sync_performed=False,
            backend="mpi", hostname="node",
        )
        repo.record_run_started(handle)
        repo.record_state_transition(StateTransition(
            model_id=model_id, from_state="preparing", to_state="running",
            at=now, run_id=handle.run_id,
        ))
        if model_id == "active":
            tracker.live_tracker.register(handle, SimpleNamespace(pid=456, poll=lambda: None))
    repo.record_run_started(RunHandle(
        run_id="run-done-older", model_id="done", model_name="older",
        model_path=tmp_path / "done", command=["rn"], cwd=tmp_path,
        start_time=now - timedelta(days=1), pid=10, log_file_name="log.out",
        sync_performed=False, backend="local", hostname="node",
    ))
    repo.record_run_finished(RunResult(
        success=False, terminal_state="failed", return_code=5, duration_seconds=2,
        model_id="done", model_name="run done", model_path=tmp_path / "done",
        command=["rn"], cwd=tmp_path, start_time=now, end_time=now + timedelta(seconds=2),
        stdout="large-output-not-needed", stderr="failure\nmessage", sync_performed=False,
        metadata={"run_id": "run-done", "pid": "123", "termination_reason": "example"},
    ))
    repo.record_state_transition(StateTransition(
        model_id="done", from_state="failed", to_state="restart",
        at=now + timedelta(seconds=3), run_id="run-done",
    ))
    repo.record_state_transition(StateTransition(
        model_id="done", from_state="restart", to_state="paused",
        at=now + timedelta(seconds=3), run_id="run-done",
    ))
    expected = sorted(
        (_resolve_model_status(row.model_id, repo, live_tracker=tracker.live_tracker)
         for row in repo.list_model_rows()),
        key=lambda row: (row.model_name.lower(), row.model_id),
    )
    statements = []

    @event.listens_for(repo._read_engine, "before_cursor_execute")
    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    assert grid_status(tracker) == expected
    queries = [stmt for stmt in statements if stmt.lstrip().upper().startswith("SELECT")]
    assert len(queries) == 1
    assert "stdout" not in queries[0].lower()
    assert "file_snapshot_json" not in queries[0].lower()
    done = next(row for row in expected if row.model_id == "done")
    assert done.model_name == "run done"
    assert done.state == "paused"
    active = next(row for row in expected if row.model_id == "active")
    assert active.state == "running" and active.pid == 456


def test_scrolling_reuses_status_until_refresh_deadline(monkeypatch):
    clock = [0.0]
    builds = []
    positions = []
    pads = []
    timeouts = []
    keys = iter([
        (0.2, ord("j")),
        (0.4, status.curses.KEY_NPAGE),
        (0.6, ord("j")),
        (0.8, status.curses.KEY_RESIZE),
        (1.1, ord("j")),
        (1.2, ord("j")),
        (2.2, -1),
        (2.3, ord("q")),
    ])

    class Screen:
        height = 3

        def timeout(self, milliseconds):
            assert milliseconds > 0
            timeouts.append(milliseconds)

        def getmaxyx(self):
            return self.height, 20

        def erase(self):
            pass

        def noutrefresh(self):
            pass

        def getch(self):
            now, key = next(keys)
            clock[0] = now
            if key == status.curses.KEY_RESIZE:
                self.height = 4
            return key

    class Pad:
        def addnstr(self, *args):
            pass

        def noutrefresh(self, scroll, *args):
            positions.append(scroll)

    def build_lines(tracker, show_resume_summary):
        builds.append(clock[0])
        return ["model"] * (12 if len(builds) == 1 else 2)

    def newpad(*args):
        pads.append(args)
        return Pad()

    monkeypatch.setattr(status.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(status, "_build_status_lines", build_lines)
    monkeypatch.setattr(status.curses, "newpad", newpad)
    monkeypatch.setattr(status.curses, "curs_set", lambda _: None)
    monkeypatch.setattr(status.curses, "doupdate", lambda: None)

    status._curses_status_loop(Screen(), object(), 1.0, True)

    assert builds == [0.0, 1.1, 2.2]
    assert len(pads) == 3
    assert positions == [0, 1, 4, 5, 5, 0, 0, 0]
    assert 190 <= timeouts[4] <= 200
    assert timeouts[5] == 1000
