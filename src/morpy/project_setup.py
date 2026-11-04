"""Project-directory creation utilities for MESA runs.

This module creates and validates project directories from MESA work templates,
including required build/run scripts and optional columns-list assets.

The goal is to provide an idempotent, reproducible project layout that can
be used by create_modeldir, compile, and run workflows.
"""

from pathlib import Path
from typing import Literal
import shutil
import uuid
from .config import MesaConfig, require_active_config
from .grid_run import GridRunItem, _normalize_path
from .repository import Tracker
from .work_setup import create_modeldir, _ensure_shebang

WorkdirMode = Literal["star", "binary"]

_REQUIRED_CONTENT = ("src", "make", "clean", "mk", "rn", "re")
_SCRIPT_NAMES = ("clean", "mk", "rn", "re")

def _columns_files_for_mode(mode: WorkdirMode) -> list[str]:
    """Return optional files always needed"""
    if mode == "binary":
        return [
            "binary_history_columns.list",
            "history_columns.list",
            "profile_columns.list",
        ]
    return ["history_columns.list", "profile_columns.list"]

def _copy_entry(src: Path, dst: Path) -> None:
    """Private helper function for copying directories and files"""
    if src.is_dir():
        shutil.copytree(src, dst, symlinks=False)
    elif src.is_file():
        shutil.copy2(src, dst)
    else:
        raise OSError(f"Unsupported path type: {src}")
    
def _validate_existing_projectdir(projectdir_path: Path) -> None:
    """Private helper function to validate if project directory creation was successful"""
    missing = [name for name in _REQUIRED_CONTENT if not (projectdir_path / name).exists()]
    if missing:
        missing_txt = ", ".join(missing)
        raise FileNotFoundError(
            f"Project directory exists but is missing required entries: {missing_txt}"
        )

def _has_run_binary_extras(src_dir: Path) -> bool:
    """Return True if src contains a file named run_binary_extras, ignoring extension."""
    for path in src_dir.rglob("*"):
        if not path.is_file():
            continue
        # Match run_binary_extras, run_binary_extras.f90, run_binary_extras.F90, etc.
        if path.name.split(".", 1)[0].lower() == "run_binary_extras":
            return True
    return False

def _refresh_src(projectdir_path: Path, src_to_copy: Path) -> None:
    """Overwrite an existing project's src with src_to_copy, atomically with rollback on failure."""
    if not src_to_copy.exists():
        raise FileNotFoundError(f"src directory not found: {src_to_copy}")
    tmp_src = projectdir_path / f".src.tmp-{uuid.uuid4().hex}"
    _copy_entry(src_to_copy, tmp_src)
    old_src = projectdir_path / "src"
    backup = projectdir_path / f".src.bak-{uuid.uuid4().hex}"
    old_src.replace(backup)
    try:
        tmp_src.replace(old_src)
    except Exception:
        backup.replace(old_src)
        raise
    finally:
        shutil.rmtree(backup, ignore_errors=True)

def _refresh_columns_files(
    projectdir_path: Path,
    mode: WorkdirMode,
    include_columns_files: bool,
    custom_columns_dir: Path | None,
    defaults_template: Path,
    star_defaults_template: Path,
) -> None:
    """Overwrite an existing project's *_columns.list files from the resolved source."""
    if custom_columns_dir is not None:
        for src in custom_columns_dir.glob("*_columns.list"):
            _copy_entry(src, projectdir_path / src.name)
    elif include_columns_files:
        for name in _columns_files_for_mode(mode):
            src = (
                star_defaults_template / name
                if name in ("history_columns.list", "profile_columns.list")
                else defaults_template / name
            )
            if src.exists():
                _copy_entry(src, projectdir_path / name)

def create_projectdir(
    projectdir_path: Path | str,
    mode: WorkdirMode,
    *,
    include_columns_files: bool = True,
    src_path: Path | str | None = None,
    columns_files_path: Path | str | None = None,
    config: MesaConfig | None = None,
) -> Path:
    """Create a MESA project directory from star/work or binary/work.

    Args:
        projectdir_path: Path to the project directory to create.
        mode: "star" or "binary"
        include_columns_files: Add applicable DEFAULT *_columns.list files to the project directory.
        src_path: Use this src folder instead of the template src folder.
        columns_files_path: Copy all *_columns.list files from this folder instead, overriding
            include_columns_files and the template defaults.
        config: MesaConfig

    Returns:
        Path to the created or validated project directory.
    """
    if config is None:
        config = require_active_config()

    if mode not in ("star", "binary"):
        raise ValueError(f"mode must be 'star' or 'binary', got: {mode!r}")

    projectdir_path = Path(projectdir_path).resolve()
    work_template = config.mesa_dir / mode / "work"
    defaults_template = config.mesa_dir / mode / "defaults"
    # We need this because the history and profile columns files always live in star, never in binary.
    star_defaults_template = config.mesa_dir / "star" / "defaults"    

    if not work_template.is_dir():
        raise FileNotFoundError(f"Template work directory does not exist: {work_template}")

    custom_src: Path | None = None
    if src_path is not None:
        custom_src = Path(src_path)
        if not custom_src.is_dir():
            raise FileNotFoundError(f"Provided src_path is not a directory: {custom_src}")

        if mode == "binary" and not _has_run_binary_extras(custom_src):
            raise FileNotFoundError(
                "Binary mode with custom src requires a run_binary_extras file "
                "in the provided src directory."
            )

    custom_columns_dir: Path | None = None
    if columns_files_path is not None:
        custom_columns_dir = Path(columns_files_path)
        if not custom_columns_dir.is_dir():
            raise FileNotFoundError(f"Provided columns_files_path is not a directory: {custom_columns_dir}")

    # Existing directory: validate scaffold, then refresh src/columns files from the supplied sources.
    if projectdir_path.exists():
        if not projectdir_path.is_dir():
            raise FileExistsError(
                f"Cannot create project directory because path exists and is not a directory: "
                f"{projectdir_path}"
            )
        _validate_existing_projectdir(projectdir_path)
        _refresh_src(projectdir_path, custom_src if custom_src is not None else (work_template / "src"))
        _refresh_columns_files(
            projectdir_path, mode, include_columns_files,
            custom_columns_dir, defaults_template, star_defaults_template,
        )
        return projectdir_path

    projectdir_path.parent.mkdir(parents=True, exist_ok=True)

    tmp_dir = projectdir_path.parent / f".{projectdir_path.name}.tmp-{uuid.uuid4().hex}"
    committed = False
    try:
        tmp_dir.mkdir(parents=False, exist_ok=False)

        # Required scaffold
        for name in _REQUIRED_CONTENT:
            if name == "src":
                continue
            src = work_template / name
            if not src.exists():
                raise FileNotFoundError(
                    f"Required template entry not found in {work_template}: {name}"
                )
            _copy_entry(src, tmp_dir / name)
            if name in _SCRIPT_NAMES:
                _ensure_shebang(tmp_dir / name)

        src_to_copy = custom_src if custom_src is not None else (work_template / "src")
        if not src_to_copy.exists():
            raise FileNotFoundError(f"src directory not found: {src_to_copy}")
        _copy_entry(src_to_copy, tmp_dir / "src")

        # Optional assets: an explicit columns_files_path overrides include_columns_files.
        if custom_columns_dir is not None:
            for src in custom_columns_dir.glob("*_columns.list"):
                _copy_entry(src, tmp_dir / src.name)
        elif include_columns_files:
            for name in _columns_files_for_mode(mode):
                if name in ("history_columns.list", "profile_columns.list"):
                    src = star_defaults_template / name
                else:
                    src = defaults_template / name
                if src.exists():
                    _copy_entry(src, tmp_dir / name)

        # Atomic promotion
        tmp_dir.replace(projectdir_path)
        committed = True
        return projectdir_path

    finally:
        if not committed and tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
    
def prepare_grid(
    project_dir: Path | str,
    grid_list: list[GridRunItem],
    *,
    restart: bool,
    db_name: str = "runs.db",
    config: MesaConfig | None = None,
    include_additional_options: bool = False,
    include_comment_blocks: bool = True) -> Tracker:
    """Create/validate model directories and the tracking DB for a grid, consistently.

    Cross-checks `restart` against whether `project_dir/db_name` already exists,
    and refuses to proceed if they disagree — this is the only guard against
    accidentally wiping existing model output or grid history.

    Models already present in the DB (matched by model_path) are not re-registered, 
    so calling this with restart=True and extra models in grid_list will register 
    only the new ones.

    Raises:
        RuntimeError if `restart` disagrees with the DB's actual existence.
    """
    project_dir = Path(project_dir)
    db_path = project_dir / db_name
    db_existed = db_path.exists()

    if restart and not db_existed:
        raise RuntimeError(
            f"restart=True but no database found at {db_path}. "
            "This looks like a first run for this project — call with restart=False instead."
        )
    if not restart and db_existed:
        raise RuntimeError(
            "------------- [MOrPy Error] -------------\n" 
            "You have called the `prepare_grid` function targeted at a `project_dir`:\n" 
            f"{project_dir}\n" 
            f"with an existing SQL database file called: `{db_name}`\n" 
            "and without setting `restart = True`.\n\n"
            "The complete execution of this function was blocked as a safety feature\n"
            "against accidentaly overwriting output of previously run models.\n\n"
            f"--->   If you want to restart your grid computation,\n"
            "       you should set `restart = True.\n\n"
            "--->   If you want to overwrite all model directories and initiate\n"
            f"       a fresh start for the grid computation you should\n"
            "       manually delete the SQL database file at:\n"
            f"       {db_path}."
            )

    overwrite = not restart
    reuse_existing = restart

    for item in grid_list:
        create_modeldir(
            model=item.model,
            projectdir_path=project_dir,
            overwrite=overwrite,
            reuse_existing=reuse_existing,
            config=config,
            include_additional_options=include_additional_options,
            include_comment_blocks=include_comment_blocks 
        )

    tracker = Tracker.create(db_path=db_path)
    known_paths = {
        _normalize_path(row.model_path)
        for row in tracker.repo.list_model_rows()
        if row.model_path is not None
    }
    # When we restart a grid but added new models, they will still be added to the DB file.
    new_models = [
        item.model for item in grid_list
        if _normalize_path(item.model.model_path) not in known_paths
    ]
    if new_models:
        tracker.repo.add_models_to_repo(models=new_models)

    return tracker