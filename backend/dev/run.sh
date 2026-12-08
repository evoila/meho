#!/usr/bin/env bash
# Local UI-dev loop: migrate the dev DB, then Tailwind watch + uvicorn reload on :8800.
# Usage: bash backend/dev/run.sh   (from anywhere; paths are absolute)
#
# Prereqs (one-time):
#   cp backend/dev/.env.dev.example backend/dev/.env.dev
#     (then set UI_SESSION_ENCRYPTION_KEY; the file says how)
#   curl -sL -o backend/dev/bin/tailwindcss \
#     https://github.com/tailwindlabs/tailwindcss/releases/download/v4.3.0/tailwindcss-macos-arm64 \
#     && chmod +x backend/dev/bin/tailwindcss
#   (the brew tailwindcss runs under node and breaks the vendored
#    DaisyUI plugin loader — use the official standalone binary)
#   Optional, for the live event feed:
#   docker run -d --name meho-redis-dev -p 6380:6379 redis:7-alpine
#
# Every start migrates the database in DATABASE_URL to the newest revision
# first, so a dev DB that is behind the branch catches up by itself. On a
# DB that is ahead (after switching to an older branch) the migration
# prints `migration_skipped` and the server starts anyway. `--reload`
# does not rerun this script: after pulling new migrations, restart it.
#
# Then open http://localhost:8800/dev/login — it mints a session and
# drops you on /ui/.
set -euo pipefail

BACKEND="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [[ ! -f "$BACKEND/dev/.env.dev" ]]; then
  echo "Copy dev/.env.dev.example to dev/.env.dev first." >&2
  exit 1
fi

cd "$BACKEND"
set -a
source dev/.env.dev
set +a

docker start meho-redis-dev >/dev/null 2>&1 || true

# The runner waits up to 300 s for a database that is still starting (right
# for a pod, not for a local file): fail at once unless told otherwise.
MIGRATION_DB_WAIT_SECONDS="${MIGRATION_DB_WAIT_SECONDS:-0}" \
  uv run python -m meho_backplane.db.migrate

"$BACKEND/dev/bin/tailwindcss" \
  -i "$BACKEND/src/meho_backplane/ui/static/src/styles.css" \
  -o "$BACKEND/src/meho_backplane/ui/static/dist/tailwind.css" \
  --watch=always &
TAILWIND_PID=$!
trap 'kill $TAILWIND_PID 2>/dev/null' EXIT

# No `exec` — the EXIT trap must survive to reap the Tailwind watcher.
uv run python -m uvicorn dev.devserver:app --host 127.0.0.1 --port 8800 --reload
