#!/bin/bash -e
# Pull a new GPU image into a SIF, as a CPU Slurm job (the cluster docs run Apptainer builds as
# jobs, with the cache on nobackup). Submitted by ww_cron.sh with IMAGE and SIF through
# --export; the GPU job waits on it with --dependency=afterok. Keeps the two newest SIFs, so a
# rollback to the previous tag needs no pull.
#SBATCH --account=wildlife04955
# A pull that downloads every layer (the first after a dependency change or a cache reset) ran
# past 45 minutes on 1 Dec 2026, and the pulls by hand that week were given 3 hours. A pull after
# a code change downloads only the app layer (#624); each log line's time shows where it went.
#SBATCH --time=03:00:00
# 21 Nov 2026: with 8G and the default /tmp, mksquashfs was OOM-killed on the 3.8 GB image;
# 32G with unpacking on nobackup (below) built it in 20 minutes.
#SBATCH --cpus-per-task=4
#SBATCH --mem=32G
#SBATCH --output=/nesi/project/wildlife04955/ww/slurm_logs/%x_%j.out

# -e again, for a run as `bash ww_pull.sl`, which skips the first line's flags.
set -eo pipefail
: "${IMAGE:?IMAGE not set}"
: "${SIF:?SIF not set}"

# Every line timestamped, Apptainer's own too, so the log shows which step took the time.
log() { echo "$(date -Is) $*"; }
stamp() { while IFS= read -r line || [ -n "$line" ]; do log "$line"; done; }

log "job ${SLURM_JOB_ID:-} on $(hostname): pulling $IMAGE into $SIF"

# Dev and production name the same image when backend/ is the same (deploy-aws.yml), so both
# crons can submit a pull of it in the same minute: each builds its own partial file, and a
# pull that starts after the SIF exists has nothing to do.
if [ -f "$SIF" ]; then
  log "$SIF exists, nothing to pull"
  exit 0
fi
PARTIAL="$SIF.${SLURM_JOB_ID:-$$}.partial"
trap 'rm -f "$PARTIAL"' EXIT

# Apptainer is on the system path (its module is retired), so no module is loaded.

# Cache and unpacking both on nobackup, not the compute node's /tmp. The cache keeps each layer
# by digest, so the next pull downloads only the layers that changed.
export APPTAINER_CACHEDIR=/nesi/nobackup/wildlife04955/ww/apptainer-cache
export APPTAINER_TMPDIR=/nesi/nobackup/wildlife04955/ww/apptainer-tmp
mkdir -p "$APPTAINER_CACHEDIR" "$APPTAINER_TMPDIR" "$(dirname "$SIF")"
log "Apptainer cache $(du -sh "$APPTAINER_CACHEDIR" | cut -f1)"

# The image is public on GHCR, so the pull needs no credential. `build`, not `pull`: the same
# SIF, but `pull` also keeps a copy of every SIF it makes in the cache (3.6 GB each).
apptainer build --force "$PARTIAL" "docker://$IMAGE" 2>&1 | stamp
mv "$PARTIAL" "$SIF"
log "SIF ready: $(du -h "$SIF" | cut -f1) after $((SECONDS / 60)) min $((SECONDS % 60)) s"

# shellcheck disable=SC2012 # names are ours, no spaces
ls -1t "$(dirname "$SIF")"/ww-backend-gpu-*.sif | tail -n +3 | xargs -r rm -f

# Bound the cache: past 10 GB (more than two sets of dependency layers, 3.8 GB each, a new set
# per dependency change) empty it, and the next pull downloads every layer once. Not while
# another pull reads it.
# The SIF is in place by now, so nothing below may fail the job: that would cancel the GPU job.
CAP_MB=10240
other_pull_running() {
  squeue --me -h -t RUNNING -o '%i %j' |
    awk -v me="${SLURM_JOB_ID:-}" '$1 != me && $2 ~ /^ww-pull-/ { found = 1 } END { exit !found }'
}
CACHE_MB="$(du -sm "$APPTAINER_CACHEDIR" | cut -f1)" || true
if [ "${CACHE_MB:-0}" -gt "$CAP_MB" ]; then
  if other_pull_running; then
    log "Apptainer cache ${CACHE_MB} MB, over ${CAP_MB} MB; another pull is running, the next pull empties it"
  else
    log "Apptainer cache ${CACHE_MB} MB, over ${CAP_MB} MB: emptying it"
    apptainer cache clean --force 2>&1 | stamp || log "apptainer cache clean failed"
  fi
fi
log "done after $((SECONDS / 60)) min $((SECONDS % 60)) s: Apptainer cache $(du -sh "$APPTAINER_CACHEDIR" | cut -f1)"
