#!/usr/bin/env bash
# Runs apt-get with the given arguments; retries after a delay when it failed to download something.
#
# While a Debian or Ubuntu mirror syncs, it serves index files that do not match its release file
# ("File has unexpected size ... Mirror sync in progress?") and drops packages the new index no
# longer lists (404). apt's own retries (Acquire::Retries) follow within seconds, too soon for a
# sync to finish, so the wait happens here. Only a failure whose output shows a download error is
# retried: a missing package fails at once. Before an install is tried again, the index is
# refreshed, since the mirror may have moved on to new package versions.
#
# APT_RETRY_DELAYS: the seconds to wait before each retry (default "30 60 120": three retries).
set -uo pipefail

PATTERN='Failed to fetch|Some index files failed to download|Hash Sum mismatch|unexpected size'
PATTERN+='|Temporary failure resolving|Could not connect|Unable to connect'
read -r -a delays <<< "${APT_RETRY_DELAYS:-30 60 120}"

log=$(mktemp)
trap 'rm -f "$log"' EXIT

attempt=0
while true; do
  apt-get "$@" 2>&1 | tee "$log"
  status=${PIPESTATUS[0]}
  if [ "$status" -eq 0 ]; then exit 0; fi
  if [ "$attempt" -ge "${#delays[@]}" ] || ! grep -Eq "$PATTERN" "$log"; then exit "$status"; fi
  delay=${delays[$attempt]}
  attempt=$((attempt + 1))
  echo "apt-retry: download failure, retrying in ${delay}s (retry $attempt of ${#delays[@]})"
  sleep "$delay"
  case " $* " in
    *" update "*) ;;
    *) apt-get -q update ;;
  esac
done
