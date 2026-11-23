#!/bin/bash
#SBATCH --account=comet_ssemgm
#SBATCH --partition=short_free
#SBATCH --job-name=morpy_grid
#SBATCH --time=00:10:00
#SBATCH --nodes=1
#SBATCH --ntasks=14              # = number of models running at the same time (MPI ranks)
#SBATCH --cpus-per-task=1        # = OMP_THREADS in the Python script
#SBATCH --mem=60G
#SBATCH --output=morpy_grid_%j.out

# Submit once with:  sbatch run_a_grid_on_slurm.sh
# The job resubmits itself until all models are finished, or MAX_RESUBMITS is reached.

MAX_RESUBMITS=3
RESUBMIT_COUNT=${RESUBMIT_COUNT:-0}

cd "$SLURM_SUBMIT_DIR"

# --- environment (adjust to your cluster) ---
module load OpenMPI/4.1.6-GCC-13.2.0
source /mnt/nfs/home/njh462/software/miniforge3/etc/profile.d/conda.sh
conda activate comet

echo "python: $(which python)"
# Does not initialise MPI: a bare `from mpi4py import MPI` here fails on clusters whose
# Open MPI lacks Slurm PMI support. Check that mpi4py's MPI matches `which mpirun`.
echo "mpirun: $(which mpirun)"
python -c "import numpy, mpi4py; print('numpy', numpy.__version__, '| mpi4py config:', mpi4py.get_config())"

export OMP_NUM_THREADS=$SLURM_CPUS_PER_TASK
export MORPY_MAX_DURATION_SECONDS=$((8 * 60)) # keep in sync with --time + use integers only!
: "${MORPY_MAX_DURATION_SECONDS:?must be set (integer seconds)}" # stop here instead of running without a time limit
export MORPY_RESUBMIT_FLAG="$SLURM_SUBMIT_DIR/.morpy_resubmit"

# `python -m mpi4py` aborts all ranks if one rank raises an error, instead of leaving
# the others waiting until the time limit.
mpirun -n "$SLURM_NTASKS" python -m mpi4py run_a_grid_on_slurm.py
# `srun python -m mpi4py run_a_grid_on_slurm.py` only works if your Open MPI was built
# with Slurm PMI support (check with your cluster's documentation).

if [ -f "$MORPY_RESUBMIT_FLAG" ]; then
    if [ "$RESUBMIT_COUNT" -lt "$MAX_RESUBMITS" ]; then
        echo "Resubmitting ($((RESUBMIT_COUNT + 1))/$MAX_RESUBMITS)"
        sbatch --export=ALL,RESUBMIT_COUNT=$((RESUBMIT_COUNT + 1)) run_a_grid_on_slurm.sh
    else
        echo "MAX_RESUBMITS ($MAX_RESUBMITS) reached. Not resubmitting."
    fi
fi
