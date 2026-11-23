'''
In this example, we extend the example called `run_a_grid_with_mpi4py.py` to work under SLURM
and a limited run duration (as is common on compute clusters).
This example comes with a SLURM script called `run_a_grid_on_slurm.sh`.

The main difference with the regular `mpi4py` example is that we need to take care of the 
fact that the script should detect whether it needs to run the grid in RESTART mode or
not. It will do this based on the presence of the DB file in the project directory.

Launch it with `mpirun -n N python -m mpi4py run_a_grid_on_slurm.py` (see the SLURM script).
The `-m mpi4py` part makes sure that an error on one rank aborts the whole job, instead of
the other ranks waiting until SLURM's time limit.
'''

import os
import time
T_START = time.monotonic()  # earliest start time; starts the counter for the max allowed run duration

from pathlib import Path

import numpy as np
from mpi4py import MPI

import morpy as mp

# MPI specific setup:
comm = MPI.COMM_WORLD
rank = comm.Get_rank()


### 1. SETTINGS ###########################################################################

MESA_DIR = Path('/mnt/nfs/home/njh462/software/mesa/mesa-r26.04.1')
MESASDK_ROOT = Path('/mnt/nfs/home/njh462/software/mesasdk/26.6.1')
MESA_VERSION = 'r26.04.1'
OMP_THREADS = int(os.environ.get('SLURM_CPUS_PER_TASK', 1)) # Get the value from the SLURM script
MODE = 'star'              # 'star' or 'binary'

# All ranks share the SQLite database (DB_NAME) inside PROJECT_DIR. Put PROJECT_DIR on a
# filesystem with coherent file locking that every compute node sees, e.g. Lustre mounted
# with `flock` (check with `mount | grep <filesystem>`). Avoid NFS paths mounted with
# `nocto` or `local_lock=...`, and node-local storage such as /tmp or /scratch if the job
# spans several nodes or must survive resubmission.
PROJECT_DIR = Path('/nobackup/proj/comet_ssemgm/morpy_test/project_dir').resolve()
DB_NAME = 'runs.db'
CACHE_DIR = Path('/nobackup/proj/comet_ssemgm/mesa_caches').resolve()  # Essential if using a shared MESA installation
                                                        # with no write access for the MESA_DIR

# Maximum duration for this run, value set in the SLURM script. Outside SLURM it defaults to 24 hrs.
# Under SLURM it is required: falling back to 24 hrs would let SLURM kill the job before MOrPy
# can stop the models cleanly.
if 'SLURM_JOB_ID' in os.environ and 'MORPY_MAX_DURATION_SECONDS' not in os.environ:
    raise RuntimeError('MORPY_MAX_DURATION_SECONDS is not set. Export it in the SLURM script '
                       '(integer seconds, slightly less than --time).')
MAX_DURATION_SECONDS = float(os.environ.get('MORPY_MAX_DURATION_SECONDS', 24 * 3600))
# Time left for MESA to stop and for MOrPy to mark models "restart" before SLURM kills the job.
# If SLURM kills the job first, models are left "running" and restart from scratch next time.
SAFETY_MARGIN_SECONDS = 2 * 60 # 2 minutes

# Rank 0 creates this file in main() when models still need to run. The SLURM script checks it.
RESUBMIT_FLAG = Path(os.environ.get('MORPY_RESUBMIT_FLAG', PROJECT_DIR / '.morpy_resubmit'))

restart_policy = mp.RestartPolicy(
    enabled=True,
    match_policy='id_or_path',   # REQUIRED for restarts: model_ids are regenerated on every run,
                                 # so models are matched to the database by their path.
    skip_completed=True,
    failed_policy='rerun',       # 'rerun' or 'skip'
    cancelled_policy='rerun',    # 'rerun' or 'skip'
    hydrate_timestamps=True,
)


### 2. MESA ENVIRONMENT (all ranks) #######################################################

mconf = mp.setup_mesa_env(mesa_dir=MESA_DIR, mesasdk_root=MESASDK_ROOT,
                          omp_num_threads=OMP_THREADS, version_name=MESA_VERSION)
def_opts = mp.build_defaults_options_from_config(mconf)


### 3. GRID DEFINITION ####################################################################
# The grid construction code it put in a function that can easliy be run again.
# The outcome of this function must give the same models, with the same names, on every run.
# Model directories are named after the model, and restarts match models by that path.
def build_grid() -> list[mp.GridRunItem]:
    base_model = mp.Model.empty(name='base')
    mp.import_inlists_from_dir(model=base_model, source_dir=MESA_DIR / MODE / 'work',
                               default_options=def_opts, config=mconf)

    # PGSTAR/BINARY is obsolete for grid computations
    base_model.remove_inlist('inlist_pgstar')

    ### Set base model inlist settings here:
    inlist_project = base_model.inlists['inlist_project']
    
    # !!!!!! Use a photo_interval small enough that a restart does not lose much progress !!!!!!
    inlist_project.set_option(name='photo_interval', 
                              value=50, 
                              namelist='controls', 
                              defaults=def_opts)

    # Remove default options from template
    inlist_project.remove_option(name = 'save_model_filename')
    inlist_project.remove_option(name = 'pgstar_flag')
    inlist_project.remove_option(name = 'save_model_when_terminate')
    inlist_project.remove_option(name = 'stop_near_zams')

    inlist_project.set_options(star_job = {'relax_Y': True, 
                                           'relax_Z': True, 
                                           'new_Y': 0.2703, 
                                           'new_Z': 0.0142
                                           }, 
                                controls = {'initial_mass': 12e0,
                                            'initial_z': 0.0142,
                                            'xa_central_lower_limit_species(1)': 'he4',
                                            'xa_central_lower_limit(1)': 1e-6,
                                            'profile_interval': 50,
                                            'max_num_profile_models': 1000,
                                            'history_interval' : 1,
                                            'terminal_interval': 1,
                                            'max_model_number': 5000,
                                            'stop_at_phase_TP_AGB': True,
                                            'use_Ledoux_criterion': True,
                                            'alpha_semiconvection': 1.0,
                                            'set_min_D_mix': True,
                                            'min_D_mix': 20,
                                            'remove_embedded_semiconvection': True,
                                            'hot_wind_scheme': 'Vink',
                                            'Vink_scaling_factor': 1e0,
                                            'cool_wind_RGB_scheme': 'Reimers',
                                            'Reimers_scaling_factor': 0.1,
                                            'cool_wind_AGB_scheme': 'Blocker',
                                            'Blocker_scaling_factor': 0.2,
                                            'mesh_delta_coeff': 0.8,
                                            'time_delta_coeff': 0.8,
                                            'min_convective_gap': 1.0
                                            }, 
                                kap = {'use_Type2_opacities': True,
                                       'Zbase': 0.0142}, 
                                defaults=def_opts
                                )
    conv_core_os = {'overshoot_scheme(%s)': 'exponential',
                    'overshoot_zone_type(%s)': 'any',
                    'overshoot_zone_loc(%s)': 'core',
                    'overshoot_bdy_loc(%s)': 'top',
                    'overshoot_f(%s)': 0.025,
                    'overshoot_f0(%s)': 0.005}

    shell_top_os = {'overshoot_scheme(%s)': 'exponential',
                    'overshoot_zone_type(%s)': 'any',
                    'overshoot_zone_loc(%s)': 'shell',
                    'overshoot_bdy_loc(%s)': 'top',
                    'overshoot_f(%s)': 0.015,
                    'overshoot_f0(%s)': 0.005}

    shell_bot_os = {'overshoot_scheme(%s)': 'exponential',
                    'overshoot_zone_type(%s)': 'any',
                    'overshoot_zone_loc(%s)': 'shell',
                    'overshoot_bdy_loc(%s)': 'bottom',
                    'overshoot_f(%s)': 0.004,
                    'overshoot_f0(%s)': 0.001}

    inlist_project.set_options(defaults=def_opts, controls = {k % 1: v for k, v in conv_core_os.items()})
    inlist_project.set_options(defaults=def_opts, controls = {k % 2: v for k, v in shell_top_os.items()})
    inlist_project.set_options(defaults=def_opts, controls = {k % 3: v for k, v in shell_bot_os.items()})

    # Chache directories - we're using a shared MESA installation!
    cache_options = {'eosDT_cache_dir': str(CACHE_DIR / 'eosDT_cache'),
                     'ionization_cache_dir': str(CACHE_DIR / 'ionization_cache'),
                     'kap_cache_dir': str(CACHE_DIR / 'kap_cache'),
                     'rates_cache_dir': str(CACHE_DIR / 'rates_cache')}
    inlist_project.set_options(star_job = cache_options, defaults = def_opts)

    # Small tweak in general inlist
    base_model.inlists['inlist'].set_option(name = 'read_extra_pgstar_inlist(1)',
                                            value = False,
                                            namelist = 'pgstar',
                                            defaults = def_opts)

    ### Vary parameters here. In this simple example, we'll create a 1D grid with varying initial mass
    items = []
    for mi in np.arange(8, 21, 1):
        name = f'M{str(mi)}'
        model = base_model.copy(model_copy_name=name, deep_copy=True)
        model.inlists['inlist_project'].set_options(
            defaults=def_opts, controls={'initial_mass': mi})
        items.append(mp.GridRunItem(model=model))
    return items


### 4. SETUP (rank 0 only) ################################################################

if rank == 0:
    RESUBMIT_FLAG.unlink(missing_ok=True) # if this run crashes, no flag is left and the job is not resubmitted

    # The database file is only created after a successful compile (see below),
    # so its existence means the project directory is fully set up.
    RESTART = (PROJECT_DIR / DB_NAME).exists()
    print(f'[MOrPy] {"RESTART" if RESTART else "FIRST RUN"} | project_dir = {PROJECT_DIR}', flush=True)

    if not RESTART:
        mp.create_projectdir(PROJECT_DIR, mode=MODE, config=mconf)
        compile_result = mp.compile_project(projectdir_path=PROJECT_DIR, mode=MODE)
        print(compile_result.pretty(2000), flush=True)
        if not compile_result.success:
            comm.Abort(1)

    grid_list = build_grid()
    tracker0 = mp.prepare_grid(PROJECT_DIR, grid_list, db_name=DB_NAME,
                               restart=RESTART, config=mconf)

    # If the previous job was killed before MOrPy could clean up, the database can still
    # hold its stop request and an expired timeout deadline. Clear both before any rank
    # starts polling, or the other ranks may stop as soon as they start.
    tracker0.repo.clear_grid_stop_request()
    tracker0.repo.clear_grid_timeout()

    # Timeout = time left in this job minus the safety margin.
    timeout = MAX_DURATION_SECONDS - SAFETY_MARGIN_SECONDS - (time.monotonic() - T_START)
    if timeout <= 0:
        print('[MOrPy] Not enough wall time left after setup.', flush=True)
        comm.Abort(1)
    print(f'[MOrPy] Grid timeout set to {timeout / 3600:.2f} h', flush=True)
else:
    grid_list = None
    timeout = None

grid_list = comm.bcast(grid_list, root=0)
timeout = comm.bcast(timeout, root=0)
comm.Barrier()

tracker = mp.Tracker.create(db_path=PROJECT_DIR / DB_NAME)


### 5. RUN ################################################################################

result = mp.run_grid(grid_list,
                     backend='mpi',
                     sync_before_run=True,
                     default_options=def_opts,
                     config=mconf,
                     capture_output=True,
                     tracker=tracker,
                     command_name='rn',      # models in state "restart" switch to `re` automatically
                     timeout=timeout,
                     restart_policy=restart_policy)


### 6. RESUBMIT? (rank 0 only) ############################################################

comm.Barrier()
if rank == 0:
    print(result, flush=True)

    # Models that count as finished. With failed_policy='skip', failed models also count.
    done_states = {'completed'}
    if restart_policy.failed_policy == 'skip':
        done_states.add('failed')
    if restart_policy.cancelled_policy == 'skip':
        done_states.add('cancelled')

    rows = tracker.repo.list_model_rows()
    pending = [r for r in rows if (r.state or '').lower() not in done_states]

    if pending:
        RESUBMIT_FLAG.touch()
        print(f'[MOrPy] {len(pending)}/{len(rows)} models not finished -> requesting resubmission', flush=True)
    else:
        print(f'[MOrPy] All {len(rows)} models finished. No resubmission.', flush=True)
