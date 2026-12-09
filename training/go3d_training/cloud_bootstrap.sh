#!/bin/bash
# User data of a cloud-run training host (go3d_training/cloud.py), run once as root by
# cloud-init. cloud-run puts the settings in front of it (BUCKET, BUCKET_REGION, RUN_ID, COMMIT,
# REPOSITORY, DEADLINE in seconds since the epoch, SIZE) and sets the promotion-loop arguments,
# --bucket included, as the positional parameters.
#
# It arms the deadline first, then installs the JDK, sbt and uv, clones the repository at the
# commit, pulls the size's promoted generations from the model bucket, runs the loop and powers
# off, which terminates the host. The log goes to s3://$BUCKET/training/logs/$RUN_ID.log every
# few minutes, shortly before the deadline and at the end, with the cause of the end.
#
# The deadline first, from DEADLINE alone (unset, it is now): the power-off terminates the host,
# whatever happens after this line. A host whose deadline cannot be armed does not run.
remaining=$((DEADLINE - $(date +%s)))
if ! shutdown -P "+$((remaining > 0 ? remaining / 60 : 0))"; then
  poweroff
  exit 1
fi

# Not set -e: every step checks its exit code, so that the log names the step that failed.
set -uo pipefail

: "${BUCKET:?}" "${BUCKET_REGION:?}" "${RUN_ID:?}" "${COMMIT:?}" "${REPOSITORY:?}"
: "${DEADLINE:?}" "${SIZE:?}"

# GO3D_*: the tests run the script in a directory of their own, with stubs of the commands
WORK=${GO3D_WORK:-/opt/go3d}
LOG=${GO3D_LOG:-/var/log/go3d-training.log}
WATCH_SECONDS=${GO3D_WATCH_SECONDS:-60}
# the log goes up this many seconds before the deadline, and every UPLOAD_TICKS watches
DEADLINE_MARGIN=${GO3D_DEADLINE_MARGIN:-180}
UPLOAD_TICKS=5
UV_VERSION=0.13.7
JDK_PACKAGE=openjdk-21-jdk-headless
# ONNX Runtime GPU 1.32 (build.sbt) loads CUDA 13, which the AMI has, and cuDNN 9
CUDNN_PACKAGE=libcudnn9-cuda-13
NVIDIA_REPOSITORY=https://developer.download.nvidia.com/compute/cuda/repos/ubuntu2404/x86_64
CUDA_LIBRARIES=${GO3D_CUDA_LIBRARIES:-/usr/local/cuda/lib64}
APT_LOCK_TIMEOUT=600
CHECKOUT=$WORK/go-3
LOG_URI=s3://$BUCKET/training/logs/$RUN_ID.log

export HOME=${HOME:-/root}
# S3 calls go to the bucket's region, whatever the host's region
export AWS_REGION=$BUCKET_REGION AWS_DEFAULT_REGION=$BUCKET_REGION
export DEBIAN_FRONTEND=noninteractive
export PATH=$WORK/sbt/bin:$WORK/bin:$PATH
export LD_LIBRARY_PATH=$CUDA_LIBRARIES${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}

mkdir -p "$WORK/bin" "$(dirname "$LOG")"
exec >>"$LOG" 2>&1

log() {
  printf '%s go3d-training: %s\n' "$(date -u +%FT%TZ)" "$*"
}

upload_log() {
  aws s3 cp --only-show-errors --region "$BUCKET_REGION" "$LOG" "$LOG_URI" ||
    log "the upload of the log to $LOG_URI failed"
}

finished=
watcher=
child=
# finish <cause> [<exit code>]: the last line of the log, its upload and the power-off
finish() {
  if [ -n "$finished" ]; then return; fi
  finished=1
  log "$1"
  if [ -n "$watcher" ]; then kill "$watcher" 2>/dev/null; fi
  upload_log
  poweroff
  exit "${2:-0}"
}
# bash runs a trap only once the foreground command ends, so the steps run in the background,
# and an interruption ends the step's command and its children before the last line of the log
interrupted() {
  if [ -n "$child" ]; then
    pkill -TERM -P "$child"
    kill -TERM "$child" 2>/dev/null
  fi
  finish "interrupted: the host shuts down (deadline or spot interruption)" 1
}
trap interrupted TERM

# uploads the log every few minutes, and with a last line shortly before the deadline
watch_deadline() {
  local ticks=0 warned=
  while sleep "$WATCH_SECONDS"; do
    ticks=$((ticks + 1))
    if [ -z "$warned" ] && [ "$(date +%s)" -ge $((DEADLINE - DEADLINE_MARGIN)) ]; then
      warned=1
      log "deadline: the run is still going, the host powers off at $(date -u -d "@$DEADLINE")"
      upload_log
    elif [ $((ticks % UPLOAD_TICKS)) -eq 0 ]; then
      upload_log
    fi
  done
}

# step <description> <command> [<argument>...]: runs the command, logs its duration, and ends
# the run if it fails
step() {
  local description=$1 started=$SECONDS code
  shift
  log "$description"
  "$@" &
  child=$!
  wait "$child"
  code=$?
  child=
  if [ "$code" -ne 0 ]; then finish "failed: $description, exit code $code" "$code"; fi
  log "$description took $((SECONDS - started)) s"
}

apt_install() {
  apt-get -q -o DPkg::Lock::Timeout="$APT_LOCK_TIMEOUT" update &&
    apt-get -q -y -o DPkg::Lock::Timeout="$APT_LOCK_TIMEOUT" install "$@"
}

# every download: HTTPS only, redirects included
fetch() {
  curl --proto '=https' --tlsv1.2 -fsSL "$@"
}

install_cudnn() {
  if compgen -G "$CUDA_LIBRARIES/libcudnn.so.9*" >/dev/null ||
    ldconfig -p | grep -q 'libcudnn\.so\.9'; then
    log "cuDNN 9 is installed"
    return 0
  fi
  fetch -o "$WORK/cuda-keyring.deb" "$NVIDIA_REPOSITORY/cuda-keyring_1.1-1_all.deb" &&
    dpkg -i "$WORK/cuda-keyring.deb" && apt_install "$CUDNN_PACKAGE"
}

install_uv() {
  fetch "https://astral.sh/uv/$UV_VERSION/install.sh" |
    env UV_INSTALL_DIR="$WORK/bin" UV_NO_MODIFY_PATH=1 sh
}

clone() {
  git clone --quiet "$REPOSITORY" "$CHECKOUT" &&
    git -C "$CHECKOUT" checkout --quiet --detach "$COMMIT"
}

# the sbt launcher of the version that the build names
install_sbt() {
  local version
  version=$(sed -n 's/^sbt\.version=//p' "$CHECKOUT/project/build.properties")
  [ -n "$version" ] &&
    fetch "https://github.com/sbt/sbt/releases/download/v$version/sbt-$version.tgz" |
    tar -xz -C "$WORK"
}

pull_models() {
  aws s3 cp --recursive --only-show-errors --region "$BUCKET_REGION" \
    "s3://$BUCKET/$SIZE/" "$CHECKOUT/models/$SIZE/"
}

# a step runs in a subshell of its own, so its cd stays there, and an interruption reaches uv
sync_training() {
  cd "$CHECKOUT/training" && uv sync --locked --no-build
}

promotion_loop() {
  cd "$CHECKOUT/training" && uv run --no-sync promotion-loop "$@"
}

log "run $RUN_ID of commit $COMMIT, promotion-loop $*"
log "deadline $(date -u -d "@$DEADLINE"), in $remaining s"
if [ "$remaining" -lt 60 ]; then finish "deadline: it passed before the run started" 1; fi
watch_deadline &
watcher=$!

nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader ||
  log "nvidia-smi found no GPU: the JVM steps will run on the CPU"
step "installing $JDK_PACKAGE" apt_install "$JDK_PACKAGE" git curl
step "installing cuDNN 9" install_cudnn
step "installing uv $UV_VERSION" install_uv
step "cloning $REPOSITORY at $COMMIT" clone
step "installing sbt" install_sbt
step "pulling s3://$BUCKET/$SIZE/" pull_models
step "syncing the training environment" sync_training
step "promotion-loop" promotion_loop "$@"
finish "done: promotion-loop finished"
