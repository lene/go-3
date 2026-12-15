#!/usr/bin/env bash
# Runs the server image hardened: a read-only root file system, /tmp on a tmpfs and the save
# directory on a volume. Checks that it serves /health and creates a game, and that the first
# move, which saves the game, finds the save directory writable.
#
# Usage: ci/test-read-only-container.sh <image>
# Writes the container's log to server.log in the current directory.
set -euo pipefail

IMAGE=${1:?usage: test-read-only-container.sh <image>}
PORT=${PORT:-6030}
URL="http://localhost:$PORT"
NAME=go3d-read-only
VOLUME=go3d-read-only-saves
# the save directory of the image: SAVE_DIR (saves) under its WORKDIR (/go-3)
SAVE_DIR=/go-3/saves

cleanup() {
  docker logs "$NAME" > server.log 2>&1 || true
  docker rm -f "$NAME" > /dev/null 2>&1 || true
  docker volume rm "$VOLUME" > /dev/null 2>&1 || true
}
trap cleanup EXIT

docker run -d --name "$NAME" --read-only --tmpfs /tmp -v "$VOLUME:$SAVE_DIR" \
  -p "$PORT:6030" "$IMAGE"

# wait until the server answers
for _ in $(seq 1 60); do
  if curl -sf "$URL/health" > /dev/null; then break; fi
  sleep 1
done
[[ "$(curl -sSf "$URL/health")" == 1 ]]

GAME_ID=$(curl -sSf "$URL/new/3" | jq -r '.id')
echo "game $GAME_ID"
BLACK=$(curl -sSf "$URL/register/$GAME_ID/@" | jq -r '.authToken')
curl -sSf "$URL/register/$GAME_ID/O" > /dev/null
curl -sSf -H "Authentication: Bearer $BLACK" "$URL/set/$GAME_ID/2/2/2" \
  | jq -e '.game.moves | length == 1'
echo "read-only container serves and saves games"
