#!/bin/bash
# Wörterbuch-Dauerbetrieb: asynchrone Inferenz + modellfreie Passes.
# Fachlogik im Wörterbuch; prozess nur als Job-Broker (modelhub_infer).
# Kein Schedule in prozess nötig — dieser Dienst tickt selbst.
set -u
cd "$(dirname "$0")/.."

# DB/API-Env aus Repo-.env (kein Überschreiben vorhandener Prozess-Env)
if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi

if [[ -z "${DICT_API_KEY:-}" ]]; then
  DICT_API_KEY="${API_KEY:-}"
fi
if [[ -z "${DICT_API_KEY:-}" ]]; then
  echo "!! DICT_API_KEY fehlt (.env ohne API_KEY=)" >&2
  exit 1
fi
export DICT_API_KEY
export DICT_API_URL="${DICT_API_URL:-http://127.0.0.1:8805}"
export MODEL_BASE_URL="${MODEL_BASE_URL:-https://modelhub.tassekaffee.com/v1}"
export MODEL_API_KEY="${MODEL_API_KEY:-dummy}"
export MODEL_NAME="${MODEL_NAME:-mistral-large-4:cloud}"
export PROZESS_URL="${PROZESS_URL:-http://127.0.0.1:8811}"
export WB_REPO_DIR="$(pwd)"
export WB_PYTHON="$(pwd)/.venv/bin/python"

LANG="${WB_AUTONOMY_LANG:-de}"
SLEEP="${WB_AUTONOMY_SLEEP_S:-45}"
LIMIT="${WB_AUTONOMY_LIMIT:-8}"
BATCH="${WB_AUTONOMY_BATCH:-4}"
INFLIGHT="${WB_AUTONOMY_INFLIGHT:-4}"
EX_LIMIT="${WB_AUTONOMY_EXAMPLE_LIMIT:-20}"
EV_LIMIT="${WB_AUTONOMY_EVIDENCE_LIMIT:-20}"
# Optional: WB_TRANSLATE_PAIRS=de:en,de:fr

echo "wb_autonomy start lang=$LANG sleep=$SLEEP model=$MODEL_NAME inflight=$INFLIGHT"
exec .venv/bin/python -u async_production.py loop \
  --language "$LANG" \
  --sleep-s "$SLEEP" \
  --limit "$LIMIT" \
  --batch-size "$BATCH" \
  --max-inflight "$INFLIGHT" \
  --example-limit "$EX_LIMIT" \
  --evidence-limit "$EV_LIMIT"
