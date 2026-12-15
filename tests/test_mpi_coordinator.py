"""Integration tests for the coordinator using short fake MESA commands."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("scenario", [
    "runs", "timeout", "stop", "cancel", "cancel_queued", "empty", "setup_error",
])
def test_coordinator_with_real_mpi(tmp_path, scenario):
    pytest.importorskip("mpi4py")
    launcher = shutil.which("mpiexec")
    if launcher is None:
        pytest.skip("MPI launcher is not available")
    env = os.environ.copy()
    env["OMPI_ALLOW_RUN_AS_ROOT"] = "1"
    env["OMPI_ALLOW_RUN_AS_ROOT_CONFIRM"] = "1"
    completed = subprocess.run(
        [launcher, "-n", "3", sys.executable, "-m", "mpi4py",
         str(Path(__file__).resolve()), str(tmp_path), scenario],
        capture_output=True, text=True, timeout=60, env=env,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def _mpi_scenario(path: Path, scenario: str) -> None:
    import threading
    import time

    from mpi4py import MPI
    from morpy.config import MesaVersion
    from morpy.grid_run import GridRunItem, RestartPolicy, cancel_model, run_grid, stop_grid
    from morpy.model import Model, ModelState
    from morpy.options import Inlist, MesaOption
    from morpy.repository import Tracker

    rank = MPI.COMM_WORLD.Get_rank()
    if scenario == "setup_error":
        try:
            run_grid(None, backend="mpi", sync_before_run=False)
        except (ValueError, RuntimeError) as exc:
            assert "requires grid items on rank 0" in str(exc)
        else:
            raise AssertionError("Missing coordinator items were accepted")
        return
    if rank == 0:
        tracker = Tracker.create(path / "runs.db")
        version = MesaVersion.parse_mesa_version("r24.08.1")
        items = []
        for index in range(0 if scenario == "empty" else 4):
            directory = path / str(index)
            directory.mkdir()
            (directory / "star").touch()
            script = directory / "rn"
            script.write_text("#!/bin/sh\n" + (
                "sleep 30\n" if scenario in {"timeout", "stop"} else
                "sleep 5\n" if scenario in {"cancel", "cancel_queued"} else "echo ran\n"
            ))
            script.chmod(0o755)
            restart_script = directory / "re"
            restart_script.write_text("#!/bin/sh\necho restarted\n")
            restart_script.chmod(0o755)
            inlist = Inlist.empty(name="inlist", mesa_version=version)
            inlist.options["dummy"] = MesaOption(
                name="dummy", default_option=".false.", current_value=".false.",
                description="", namelist="star_job",
            )
            model = Model.empty(name=str(index), mesa_version=version)
            model.model_path = directory
            model.add_inlist(inlist)
            if scenario == "runs" and index == 0:
                model.state = ModelState.COMPLETED
            elif scenario == "runs" and index == 1:
                model.state = ModelState.RESTART
            elif scenario == "cancel_queued" and index == 3:
                model.state = ModelState.QUEUED
            items.append(GridRunItem(model))
        tracker.repo.add_models_to_repo(item.model for item in items)
        errors = []
        if scenario in {"stop", "cancel", "cancel_queued"}:
            def request_control():
                try:
                    for _ in range(200):
                        running = [r for r in tracker.repo.list_model_rows() if r.state == "running"]
                        if running and tracker.repo.is_mpi_coordinator_active():
                            if scenario == "stop":
                                stop_grid(tracker=tracker, restart=True)
                            else:
                                target = (items[3].model.model_id if scenario == "cancel_queued"
                                          else running[0].model_id)
                                cancel_model(target, tracker=tracker)
                            return
                        time.sleep(0.05)
                    raise TimeoutError("No model started")
                except Exception as exc:
                    errors.append(exc)
            thread = threading.Thread(target=request_control)
            thread.start()
    else:
        tracker = None
        items = None

    result = run_grid(
        items, backend="mpi", tracker=tracker, restart_policy=RestartPolicy(),
        sync_before_run=False, timeout=1.0 if scenario == "timeout" else 30.0,
    )
    if rank == 0:
        assert tracker is not None
        if scenario in {"stop", "cancel", "cancel_queued"}:
            thread.join(timeout=10)
            assert not thread.is_alive()
            assert not errors, errors
        if scenario == "runs":
            assert result.total == 3
            assert result.completed == 3
            assert (path / "1" / "log.out").read_text().strip() == "restarted"
        elif scenario in {"timeout", "stop"}:
            assert result.cancelled >= 1
            states = [row.state for row in tracker.repo.list_model_rows()]
            assert "restart" in states
            assert "running" not in states
        elif scenario in {"cancel", "cancel_queued"}:
            assert result.cancelled == 1, result
            assert result.completed == 3, result
        else:
            assert result.total == 0
        assert not tracker.repo.is_mpi_coordinator_active()


if __name__ == "__main__":
    _mpi_scenario(Path(sys.argv[1]), sys.argv[2])
