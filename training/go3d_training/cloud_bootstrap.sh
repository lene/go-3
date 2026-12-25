#!/bin/bash
# User data of a cloud-run training host (go3d_training/cloud.py), run once as root by
# cloud-init, without its comment lines. cloud-run puts the settings in front of it (BUCKET,
# BUCKET_REGION, RUN_ID, COMMIT, REPOSITORY, DEADLINE in seconds since the epoch, SIZE,
# STATUS_BUCKET, empty without a status page, GROUP and MAX_HOSTS) and sets the promotion-loop
# arguments, --bucket included, as the positional parameters.
#
# With GROUP, the Auto Scaling group of that name starts a new host for one that is reclaimed, up
# to MAX_HOSTS (it ends the group itself past them). The hosts share the run id, the deadline and
# the log, which each goes on with, and the one that ends the run ends the group.
#
# It arms the deadline first, then installs the JDK, sbt and uv, clones the repository at the
# commit, pulls the size's promoted generations from the model bucket and the loop's state that an
# earlier run left, builds the engine once, runs the loop and powers off, which terminates the
# host. The log goes to s3://$BUCKET/training/logs/$RUN_ID.log, the size's public status to
# s3://$STATUS_BUCKET/status/$SIZE.json with it, and the loop's unpublished state (self-play
# records, candidates, rejected candidates, match log) to s3://$BUCKET/training/state/$SIZE/,
# every few minutes, shortly before the deadline and at the end, with the cause of the end in the
# log. While the loop runs, the GPU's load goes to the log once a minute. A spot interruption
# notice ends the run at once, so that its state reaches the bucket, and so does the stop marker
# s3://$BUCKET/training/control/$RUN_ID/stop, which the training dashboard writes.
#
# A commit whose loop has no --engine runs sbt in every step, one without --log gets no run log,
# and one without go3d_training/status.py writes no status: a relaunch of an older commit runs as
# it did.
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
STATUS_BUCKET=${STATUS_BUCKET:-}
GROUP=${GROUP:-}
MAX_HOSTS=${MAX_HOSTS:-1}
STARTED=$(date +%s)

# GO3D_*: the tests run the script in a directory of their own, with stubs of the commands
WORK=${GO3D_WORK:-/opt/go3d}
LOG=${GO3D_LOG:-/var/log/go3d-training.log}
# a watch looks for a spot interruption notice, which comes 2 minutes before the interruption
WATCH_SECONDS=${GO3D_WATCH_SECONDS:-10}
# the log and the state go up this many seconds before the deadline, and every UPLOAD_TICKS
# watches: 5 minutes
DEADLINE_MARGIN=${GO3D_DEADLINE_MARGIN:-180}
UPLOAD_TICKS=${GO3D_UPLOAD_TICKS:-30}
# the stop marker is looked for every STOP_TICKS watches: every minute
STOP_TICKS=${GO3D_STOP_TICKS:-6}
# the instance metadata service, over HTTP on the link-local address
IMDS=${GO3D_IMDS:-http://169.254.169.254}
IMDS_TIMEOUT=2
# a stopped step gets this long after TERM to end, before KILL
STOP_SECONDS=${GO3D_STOP_SECONDS:-30}
# the time limit of one sync of a push, so that a hung one leaves time for the next
PUSH_SECONDS=60
# the time limit of a status write's two calls, so that neither holds up the watcher
STATUS_SECONDS=60
# a clone that fails (GitHub answers 503 now and then) is tried again, CLONE_TRIES times in all
CLONE_TRIES=3
CLONE_RETRY_SECONDS=${GO3D_CLONE_RETRY_SECONDS:-30}
UV_VERSION=0.13.7
JDK_PACKAGE=openjdk-21-jdk-headless
# ONNX Runtime GPU 1.32 (build.sbt) loads CUDA 13, which the AMI has, and cuDNN 9
CUDNN_PACKAGE=libcudnn9-cuda-13
NVIDIA_REPOSITORY=https://developer.download.nvidia.com/compute/cuda/repos/ubuntu2404/x86_64
CUDA_LIBRARIES=${GO3D_CUDA_LIBRARIES:-/usr/local/cuda/lib64}
APT_LOCK_TIMEOUT=600
CHECKOUT=$WORK/go-3
LOG_URI=s3://$BUCKET/training/logs/$RUN_ID.log
STOP_KEY=training/control/$RUN_ID/stop
# the log of the run's hosts before this one
EARLIER_LOG=$WORK/earlier.log
# every host of the run leaves an object here, named after its instance
HOSTS_PREFIX=training/logs/$RUN_ID/hosts/
# the tries of each call about the group's hosts, CLONE_RETRY_SECONDS apart
GROUP_TRIES=3
# there once the watcher saw the stop marker, for the cause of the end
STOP_REQUESTED=$WORK/stop-requested
# the loop's store and records of the size, as promotion-loop finds them from training/
MODELS=$CHECKOUT/models/$SIZE
RECORDS=$CHECKOUT/selfplay/$SIZE
MATCH_LOG=matches.jsonl
# the test log, of the bot series that --bot-series plays: in the state, which the pull brings back
TEST_LOG=tests.jsonl
STATE_URI=s3://$BUCKET/training/state/$SIZE
# there once the state is pulled: before that, a push with --delete would empty the state
STATE_PULLED=$WORK/state-pulled
# where the pull puts the state's match log, to compare it with the published one
STATE_COPY=$WORK/state
# the generations pulled from the bucket, one per line: the push leaves them out
PUBLISHED=$WORK/published
# a candidate's record of the games of its match that finished (go3d.engine.MatchProgress)
PROGRESS_FILE=match-progress.jsonl
# the engine's launcher, which `sbt engine/stage` builds once (build.sbt), for the loop's --engine
ENGINE=$CHECKOUT/engine/target/universal/stage/bin/go-3d-engine
# the staged engine of the commit, kept by the first host that built it (a tar, since its jars
# are compressed already)
ENGINE_URI=s3://$BUCKET/training/engine/$COMMIT.tar
LOOP=$CHECKOUT/training/go3d_training/loop.py
STATUS_WRITER=$CHECKOUT/training/go3d_training/status.py
# there once the training environment is synced, in which the status writer runs
SYNCED=$WORK/synced
STATUS_FILE=$WORK/status.json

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

# the size's public status from the log and the match log, by a checkout that has the writer,
# with the periodic uploads of the log and at the end, not on the way to an interruption; each
# call has STATUS_SECONDS, and a failed write is logged, and the run goes on
write_status() {
  if [ -z "$STATUS_BUCKET" ] || [ ! -e "$SYNCED" ] || [ ! -f "$STATUS_WRITER" ]; then return 0; fi
  if ! (cd "$CHECKOUT/training" && timeout -k 5 "$STATUS_SECONDS" uv run --no-sync python -m \
    go3d_training.status host --size "$SIZE" --log "$LOG" --match-log "$MODELS/$MATCH_LOG" \
    --started "$STARTED" --deadline "$DEADLINE") >"$STATUS_FILE" ||
    ! timeout -k 5 "$STATUS_SECONDS" aws s3 cp --only-show-errors --region "$BUCKET_REGION" \
      --content-type application/json --cache-control no-cache "$STATUS_FILE" \
      "s3://$STATUS_BUCKET/status/$SIZE.json"; then
    log "the status of size $SIZE could not be written"
  fi
}

# has_option <option>: whether the checkout's loop takes the option
has_option() {
  grep -qs -- "\"$1\"" "$LOOP"
}

# mirror <source> <destination> [<filter>...]: the files that differ, from the source to the
# destination, which loses the files that the source does not have; a sync that takes more than
# PUSH_SECONDS fails
mirror() {
  local source=$1 destination=$2
  shift 2
  timeout -k 5 "$PUSH_SECONDS" aws s3 sync --delete --only-show-errors --region "$BUCKET_REGION" \
    "$@" "$source" "$destination"
}

# mirrors the store's part that is not published yet (a generation promoted but not published,
# candidates, rejected candidates, the match and test logs), then the larger records, to the
# state. Hidden files and directories are partial: a record being written, the staging directory
# of training. A failed push is logged, and the next one catches up.
push_state() {
  local hidden=(--exclude '.*' --exclude '*/.*') bucket_copies=() generation
  if [ ! -e "$STATE_PULLED" ]; then return 0; fi
  while read -r generation; do bucket_copies+=(--exclude "$generation/*"); done <"$PUBLISHED"
  mirror "$MODELS/" "$STATE_URI/models/" --exclude '*' --include '[0-9]*/*' \
    --include 'candidates/*' --include 'rejected/*' --include "$MATCH_LOG" --include "$TEST_LOG" \
    "${bucket_copies[@]}" "${hidden[@]}" ||
    log "the push of the store to $STATE_URI/models/ failed"
  mirror "$RECORDS/" "$STATE_URI/selfplay/" "${hidden[@]}" ||
    log "the push of the records to $STATE_URI/selfplay/ failed"
}

# descendants <pid>: every process under it
descendants() {
  local pid
  for pid in $(pgrep -P "$1"); do
    echo "$pid"
    descendants "$pid"
  done
}

# running <pid>...: whether one of the processes runs (a zombie has ended)
running() {
  local pid state
  for pid in "$@"; do
    state=$(ps -o stat= -p "$pid" 2>/dev/null) && [ "${state:0:1}" != Z ] && return 0
  done
  return 1
}

# stop <pid>: TERM to the process and everything under it, then KILL to those that still run
# after STOP_SECONDS, and to what they started since the TERM
stop() {
  local pids waited=0 pid
  mapfile -t pids < <(echo "$1"; descendants "$1")
  kill -TERM "${pids[@]}" 2>/dev/null
  while running "${pids[@]}" && [ "$waited" -lt "$STOP_SECONDS" ]; do
    sleep 1
    waited=$((waited + 1))
  done
  for pid in "${pids[@]}"; do
    mapfile -t -O "${#pids[@]}" pids < <(descendants "$pid")
  done
  for pid in "${pids[@]}"; do
    if running "$pid"; then kill -KILL "$pid" 2>/dev/null; fi
  done
}

finished=
watcher=
child=
# finish <cause> [<exit code>]: the last line of the log, its upload and the power-off
finish() {
  if [ -n "$finished" ]; then return; fi
  finished=1
  # the watcher's own push or upload would race the last ones
  if [ -n "$watcher" ]; then stop "$watcher"; fi
  push_state
  log "$1"
  upload_log
  write_status
  # after an interruption before the deadline, the group starts the run's next host
  if [[ $1 != interrupted:* ]] || [ $((DEADLINE - $(date +%s))) -le 60 ]; then end_group; fi
  poweroff
  exit "${2:-0}"
}
# bash runs a trap only once the foreground command ends, so the steps run in the background,
# and an interruption ends the step's command and everything under it (the loop's sbt and JVM
# among them, which write the store) before the state is pushed
interrupted() {
  if [ -n "$child" ]; then stop "$child"; fi
  if [ -e "$STOP_REQUESTED" ]; then
    finish "stopped: the stop marker s3://$BUCKET/$STOP_KEY is set, a later run goes on from here"
  fi
  finish "interrupted: the host shuts down (deadline or spot interruption)" 1
}
trap interrupted TERM

# a token of the instance metadata service (IMDSv2)
imds_token() {
  curl -fs --max-time "$IMDS_TIMEOUT" -X PUT \
    -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' "$IMDS/latest/api/token"
}

# metadata <token> <path>: an entry of the instance's metadata
metadata() {
  curl -fs --max-time "$IMDS_TIMEOUT" -H "X-aws-ec2-metadata-token: $1" \
    "$IMDS/latest/meta-data/$2"
}

# spot_notice <token>: the spot interruption notice, {"action": ..., "time": ...}, if AWS sent
# one; the metadata service answers 404 without it
spot_notice() {
  metadata "$1" spot/instance-action
}

# terminates this host and takes it out of its group's desired capacity, so that the group starts
# no other. If it fails, the group's next host finds the run over (continue_run) and tries again.
end_group() {
  if [ -z "$GROUP" ]; then return 0; fi
  if ! retry leave_group; then log "the group $GROUP could not be ended"; fi
}

leave_group() {
  local token instance region
  token=$(imds_token) && instance=$(metadata "$token" instance-id) &&
    region=$(metadata "$token" placement/region) &&
    aws autoscaling terminate-instance-in-auto-scaling-group --region "$region" \
      --instance-id "$instance" --should-decrement-desired-capacity >/dev/null
}

# retry <command>: up to GROUP_TRIES times
retry() {
  local try
  for ((try = 1; try <= GROUP_TRIES; try++)); do
    if [ "$try" -gt 1 ]; then sleep "$CLONE_RETRY_SECONDS"; fi
    if "$@"; then return 0; fi
  done
  return 1
}

# the number of objects under a prefix; the CLI has a KeyCount only without its pagination
count_objects() {
  aws s3api list-objects-v2 --no-paginate --bucket "$BUCKET" --region "$BUCKET_REGION" \
    --prefix "$1" --query KeyCount --output text
}

# writes this host's own object, whatever becomes of it, and counts those of the run's hosts
hosts=0
count_hosts() {
  local token instance
  token=$(imds_token) && instance=$(metadata "$token" instance-id) &&
    aws s3 cp --only-show-errors --region "$BUCKET_REGION" - \
      "s3://$BUCKET/$HOSTS_PREFIX$instance" <<<"$RUN_ID" &&
    hosts=$(count_objects "$HOSTS_PREFIX") && [ "$hosts" -ge 1 ]
}

# the log of the run's earlier hosts, if there is one; fails if S3 does not say so
earlier_log() {
  local found
  found=$(count_objects "${LOG_URI#"s3://$BUCKET/"}") || return 1
  if [ "$found" = 0 ]; then return 0; fi
  aws s3 cp --only-show-errors --region "$BUCKET_REGION" "$LOG_URI" "$EARLIER_LOG"
}

# a host of a group goes on with the log of the hosts before it, which tells whether the run is
# over already (the last of its lines below is no start of a host). Without that answer it trains
# nothing, and the group's next host asks again, up to MAX_HOSTS of them.
continue_run() {
  local last=
  if ! retry count_hosts || ! retry earlier_log; then
    if [ "$hosts" -ge "$MAX_HOSTS" ]; then end_group; fi
    poweroff
    exit 1
  fi
  if [ -s "$EARLIER_LOG" ]; then read_earlier_log; fi
  if [ "$hosts" -gt "$MAX_HOSTS" ]; then finish "stopped: the run has used its $MAX_HOSTS hosts"; fi
}

read_earlier_log() {
  last=$(grep -aoE '^[^ ]+ go3d-training: (run|done|failed|stopped|deadline: it passed) ?' \
    "$EARLIER_LOG" | tail -n 1)
  if [ -n "$last" ] && [[ $last != *" run "* ]]; then
    end_group
    poweroff
    exit 0
  fi
  cat "$EARLIER_LOG"
}

# the time the stop marker was written, if it is there; without it S3 answers 404 (403 to a role
# without s3:ListBucket), and either is no marker
stop_marker() {
  aws s3api head-object --bucket "$BUCKET" --key "$STOP_KEY" --region "$BUCKET_REGION" \
    --cli-connect-timeout 5 --cli-read-timeout 5 --query LastModified --output text 2>/dev/null
}

# pushes the state and uploads the log every few minutes, and with a last line shortly before the
# deadline; on a spot interruption notice or the stop marker, it ends the run through the TERM
# trap of the main shell
watch_deadline() {
  local ticks=0 warned='' silent='' token notice at
  while sleep "$WATCH_SECONDS"; do
    ticks=$((ticks + 1))
    if [ $((ticks % STOP_TICKS)) -eq 0 ] && at=$(stop_marker); then
      log "stop requested: ${at:-at an unknown time} (s3://$BUCKET/$STOP_KEY)"
      touch "$STOP_REQUESTED"
      upload_log
      kill -TERM $$
      return
    fi
    if ! token=$(imds_token); then
      if [ -z "$silent" ]; then
        silent=1
        log "the instance metadata service $IMDS does not answer: no spot notice can be seen"
      fi
    elif notice=$(spot_notice "$token") && [ -n "$notice" ]; then
      at=$(printf '%s' "$notice" | sed -n 's/.*"time" *: *"\([^"]*\)".*/\1/p')
      log "spot interruption: AWS reclaims the host at ${at:-an unknown time} ($notice)"
      # the dashboard relaunches on this line: it goes up before the host can die
      upload_log
      kill -TERM $$
      return
    fi
    if [ -z "$warned" ] && [ "$(date +%s)" -ge $((DEADLINE - DEADLINE_MARGIN)) ]; then
      warned=1
      log "deadline: the run is still going, the host powers off at $(date -u -d "@$DEADLINE")"
      push_state
      upload_log
      write_status
    elif [ $((ticks % UPLOAD_TICKS)) -eq 0 ]; then
      push_state
      upload_log
      write_status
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
  local try code
  for ((try = 1; ; try++)); do
    git clone --quiet "$REPOSITORY" "$CHECKOUT" && break
    code=$?
    rm -rf "$CHECKOUT"
    if [ "$try" -ge "$CLONE_TRIES" ]; then return "$code"; fi
    log "the clone failed (exit code $code), cloning again in $CLONE_RETRY_SECONDS s"
    sleep "$CLONE_RETRY_SECONDS"
  done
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
  mkdir -p "$MODELS" &&
    aws s3 cp --recursive --only-show-errors --region "$BUCKET_REGION" \
      "s3://$BUCKET/$SIZE/" "$MODELS/" &&
    find "$MODELS" -mindepth 1 -maxdepth 1 -type d -name '[0-9]*' -printf '%f\n' |
    sort -n >"$PUBLISHED"
}

# merge_match_logs <published> <mirrored>: the match log only grows, so of the published one and
# that of the state the longer is the later, if the shorter is its start; else the pull fails
merge_match_logs() {
  local published=$1 mirrored=$2 longer shorter
  if [ ! -f "$mirrored" ]; then return 0; fi
  if [ ! -f "$published" ]; then cp "$mirrored" "$published"; return; fi
  if [ "$(wc -c <"$mirrored")" -gt "$(wc -c <"$published")" ]; then
    longer=$mirrored shorter=$published
  else
    longer=$published shorter=$mirrored
  fi
  if ! head -c "$(wc -c <"$shorter")" "$longer" | cmp -s - "$shorter"; then
    log "the match logs s3://$BUCKET/$SIZE/$MATCH_LOG and $STATE_URI/models/$MATCH_LOG differ:" \
      "neither continues the other"
    return 1
  fi
  if [ "$longer" = "$mirrored" ]; then cp "$mirrored" "$published"; fi
}

# the state that an earlier run of the size pushed, none for a fresh size
pull_state() {
  mkdir -p "$RECORDS" "$MODELS" &&
    aws s3 sync --only-show-errors --region "$BUCKET_REGION" \
      "$STATE_URI/selfplay/" "$RECORDS/" &&
    aws s3 sync --only-show-errors --region "$BUCKET_REGION" --exclude "$MATCH_LOG" \
      "$STATE_URI/models/" "$MODELS/" &&
    aws s3 sync --only-show-errors --region "$BUCKET_REGION" --exclude '*' \
      --include "$MATCH_LOG" "$STATE_URI/models/" "$STATE_COPY/" &&
    merge_match_logs "$MODELS/$MATCH_LOG" "$STATE_COPY/$MATCH_LOG" || return
  log "state: $(find "$RECORDS" -name '*.json' | wc -l) self-play records," \
    "$(find "$MODELS" -path "*/candidates/*/$PROGRESS_FILE" | wc -l) interrupted matches"
  touch "$STATE_PULLED"
}

# the engine's launcher, which the loop runs instead of sbt in every step: the commit's from the
# bucket, else built once and kept there for the next host of the commit. A missing or broken
# copy is built over; a failed upload only costs the next host the build.
build_engine() {
  local universal=$CHECKOUT/engine/target/universal
  mkdir -p "$universal" || return
  if aws s3 cp --region "$BUCKET_REGION" --only-show-errors "$ENGINE_URI" - 2>/dev/null |
    tar -x -C "$universal" 2>/dev/null && [ -x "$ENGINE" ]; then
    log "the engine of $COMMIT came from $ENGINE_URI"
    return
  fi
  rm -rf "$universal/stage"
  cd "$CHECKOUT" && sbt -batch -Dsbt.log.noformat=true engine/stage && [ -x "$ENGINE" ] || return
  tar -c -C "$universal" stage |
    aws s3 cp --region "$BUCKET_REGION" --only-show-errors - "$ENGINE_URI" ||
    log "the engine could not be kept in $ENGINE_URI"
}

# a step runs in a subshell of its own, so its cd stays there, and an interruption reaches uv
sync_training() {
  cd "$CHECKOUT/training" && uv sync --locked --no-build && touch "$SYNCED"
}

# the loop writes its run log to the host's log, which captures its output already, runs the
# engine's launcher, and leaves the state's pull and push to the host; a loop of a commit before
# --log gets no log, one before --engine runs sbt, one before --host-syncs-state has no state
# sync of its own
promotion_loop() {
  cd "$CHECKOUT/training" || return
  if has_option --log; then set -- "$@" --log "$LOG"; fi
  if has_option --engine; then set -- "$@" --engine "$ENGINE"; fi
  if has_option --host-syncs-state; then set -- "$@" --host-syncs-state; fi
  uv run --no-sync promotion-loop "$@"
}

if [ -n "$GROUP" ]; then continue_run; fi
log "run $RUN_ID of commit $COMMIT, promotion-loop $*"
log "deadline $(date -u -d "@$DEADLINE"), in $remaining s"
if [ "$remaining" -lt 60 ]; then finish "deadline: it passed before the run started" 1; fi
# the start goes up at once: a host that is reclaimed before the first upload counts too
if [ -n "$GROUP" ]; then upload_log; fi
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
step "pulling the state $STATE_URI/" pull_state
if has_option --engine; then step "building the engine" build_engine; fi
step "syncing the training environment" sync_training
step "promotion-loop" promotion_loop "$@"
finish "done: promotion-loop finished"
