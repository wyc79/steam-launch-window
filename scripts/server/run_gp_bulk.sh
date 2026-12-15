#!/usr/bin/env bash
# Run the Games Popularity premium-month backfill on an always-on Linux box.
# Works in chunks: collect for CHUNK_MINUTES, push gp/ to Hugging Face, repeat
# until collect_gp reports "done". Safe to stop and restart.
#
# Env vars:
#   REPO            repo checkout (default: two folders up from this script)
#   ENV_FILE        file with GP_API_KEY, HF_TOKEN, HF_DATASET_REPO (default: $REPO/.env)
#   DATA_DIR        clone of the data branch, git clone --depth 1 -b data (default: $HOME/steam-launch-data)
#   GP_ROOT         working copy of the dataset's gp/ folder (default: $REPO/_gp_bulk)
#   GP_BUDGET       requests per UTC day, passed as --budget (default: 190000)
#   GP_INTERVAL     seconds between requests (default: 0.4)
#   CHUNK_MINUTES   minutes of collecting before each push (default: 60)
#   GP_CHECKPOINT   jobs between saves; each save buffers about 450 MB of player points at 2000 (default: 2000)
#   REFRESH_BEFORE  required, ISO date: the day premium starts
set -euo pipefail

REPO="${REPO:-$(cd "$(dirname "$0")/../.." && pwd)}"
ENV_FILE="${ENV_FILE:-$REPO/.env}"
DATA_DIR="${DATA_DIR:-$HOME/steam-launch-data}"
GP_ROOT="${GP_ROOT:-$REPO/_gp_bulk}"
GP_BUDGET="${GP_BUDGET:-190000}"
GP_INTERVAL="${GP_INTERVAL:-0.4}"
CHUNK_MINUTES="${CHUNK_MINUTES:-60}"
GP_CHECKPOINT="${GP_CHECKPOINT:-2000}"
: "${REFRESH_BEFORE:?set REFRESH_BEFORE to the premium start day, YYYY-MM-DD}"
cd "$REPO"

if [ ! -f "$ENV_FILE" ]; then
  echo "missing $ENV_FILE (needs GP_API_KEY, HF_TOKEN, HF_DATASET_REPO)" >&2
  exit 1
fi
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a
: "${GP_API_KEY:?missing in $ENV_FILE}" "${HF_TOKEN:?missing in $ENV_FILE}" "${HF_DATASET_REPO:?missing in $ENV_FILE}"

if [ ! -x .venv/bin/python ]; then
  echo "creating virtualenv"
  python3 -m venv .venv
  .venv/bin/pip install -q --upgrade pip
  .venv/bin/pip install -q ".[hf]"
fi
# a venv made by another script (pip install .) lacks huggingface_hub, which hf_sync needs
.venv/bin/python -c "import huggingface_hub" 2>/dev/null || .venv/bin/pip install -q ".[hf]"

if [ ! -f "$GP_ROOT/.hf_parent" ]; then
  echo "first run: pulling gp state from $HF_DATASET_REPO"
  .venv/bin/python -m pipeline.hf_sync pull --repo "$HF_DATASET_REPO" --dest "$GP_ROOT" \
    --require gp/state.csv --file gp/runs.csv --file gp/latest_followers.csv
fi

# Rows in runs.csv; 0 when the file is missing.
runs_rows() {
  .venv/bin/python - "$GP_ROOT/gp/runs.csv" <<'PY'
import csv, os, sys
p = sys.argv[1]
print(len(list(csv.DictReader(open(p, newline="")))) if os.path.exists(p) else 0)
PY
}
# The last row's "stopped"; empty when the file is missing or has no rows.
last_stopped() {
  .venv/bin/python - "$GP_ROOT/gp/runs.csv" <<'PY'
import csv, os, sys
p = sys.argv[1]
rows = list(csv.DictReader(open(p, newline=""))) if os.path.exists(p) else []
print(rows[-1]["stopped"] if rows else "")
PY
}

push_gp() {
  .venv/bin/python -m pipeline.hf_sync push --rebase --repo "$HF_DATASET_REPO" \
      --src "$GP_ROOT" --message "$1"
}
push_failed() {
  echo "push failed; stopping. Fix it by hand (never overwrite the hub copy), then run again." >&2
  exit 1
}

# Push what a killed chunk left behind. If another writer got in first, stop now,
# not after a whole chunk of requests.
push_gp "gp bulk start $(date -u +%Y-%m-%dT%H:%M)" || push_failed

failures=0
while true; do
  git -C "$DATA_DIR" fetch --depth 1 origin data
  git -C "$DATA_DIR" reset --hard FETCH_HEAD

  rows_before="$(runs_rows)"
  set +e
  .venv/bin/python -m pipeline.collect_gp --data-dir "$DATA_DIR" --gp-dir "$GP_ROOT/gp" \
    --budget "$GP_BUDGET" --gp-interval "$GP_INTERVAL" --max-minutes "$CHUNK_MINUTES" \
    --checkpoint "$GP_CHECKPOINT" --refresh-before "$REFRESH_BEFORE"
  code=$?
  set -e
  echo "collect_gp exited with $code"

  push_gp "gp bulk $(date -u +%Y-%m-%dT%H:%M)" || push_failed

  # A chunk that wrote no new row failed before it started: never trust the old value.
  stopped=""
  if [ "$(runs_rows)" -gt "$rows_before" ]; then
    stopped="$(last_stopped)"
  fi
  if [ -z "$stopped" ] || [ "$stopped" = running ]; then
    failures=$((failures + 1))
    if [ "$failures" -ge 3 ]; then
      echo "collect_gp left no finished run row 3 times in a row; stopping. Check the log above." >&2
      exit 1
    fi
  else
    failures=0
  fi
  echo "stopped: ${stopped:-unknown}"
  case "$stopped" in
    done) echo "bulk run complete"; exit 0 ;;
    time) ;;
    budget|rate_limited) echo "sleeping 1 hour"; sleep 3600 ;;
    *) echo "sleeping 5 minutes"; sleep 300 ;;
  esac
done
