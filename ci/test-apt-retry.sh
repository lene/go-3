#!/usr/bin/env bash
# Self-test of ci/apt-retry.sh against a fake apt-get: a download failure is retried, a missing
# package is not, the retries end after APT_RETRY_DELAYS, and an install refreshes the index first.
set -euo pipefail

retry="$(cd "$(dirname "$0")" && pwd)/apt-retry.sh"
dir=$(mktemp -d)
trap 'rm -rf "$dir"' EXIT

cat > "$dir/apt-get" <<'EOF'
#!/usr/bin/env bash
echo "$*" >> "$FAKE_APT_DIR/calls"
calls=$(wc -l < "$FAKE_APT_DIR/calls")
case "$FAKE_APT_MODE" in
  sync-once)
    if [ "$calls" -eq 1 ]; then
      echo "E: Failed to fetch http://archive.ubuntu.com/Packages.gz  File has unexpected size"
      exit 100
    fi
    echo "Reading package lists... Done"; exit 0 ;;
  missing) echo "E: Unable to locate package nosuchpackage" >&2; exit 100 ;;
  sync-always) echo "E: Some index files failed to download." >&2; exit 100 ;;
  404-once)
    if [ "$calls" -eq 1 ]; then
      echo "E: Failed to fetch http://archive.ubuntu.com/jq.deb  404  Not Found"; exit 100
    fi
    exit 0 ;;
esac
EOF
chmod +x "$dir/apt-get"

failed=0

# check <mode> <expected exit status> <expected apt-get calls, joined by "|"> <apt-get arguments>
check() {
  local mode=$1 expected_status=$2 expected_calls=$3
  shift 3
  : > "$dir/calls"
  local status=0
  FAKE_APT_DIR="$dir" FAKE_APT_MODE="$mode" APT_RETRY_DELAYS="0 0 0" PATH="$dir:$PATH" \
    "$retry" "$@" > "$dir/out" 2>&1 || status=$?
  local calls
  calls=$(paste -sd '|' "$dir/calls")
  if [ "$status" -eq "$expected_status" ] && [ "$calls" = "$expected_calls" ]; then
    echo "ok: $mode"
  else
    echo "FAIL: $mode expected status $expected_status and calls '$expected_calls'," \
      "got status $status and calls '$calls'"
    failed=1
  fi
}

check sync-once 0 "-y update|-y update" -y update
if ! grep -q '^Reading package lists... Done$' "$dir/out"; then
  echo "FAIL: sync-once expected the apt-get output on stdout"
  failed=1
fi
check missing 100 "-y install nosuchpackage" -y install nosuchpackage
check sync-always 100 "update|update|update|update" update
# a package the mirror no longer has needs the new index before the install is tried again
check 404-once 0 "-y install jq|-q update|-y install jq" -y install jq

exit "$failed"
