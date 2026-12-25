#!/usr/bin/env bash
set -euo pipefail

export ANTIGRAVITY_STUDIO_SUPERVISED=1
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

OLD_HEAD=""
NEW_HEAD=""
if [ "${ANTIGRAVITY_STUDIO_SKIP_UPDATE:-0}" != "1" ] && [ -d ".git" ] && command -v git >/dev/null 2>&1; then
  echo "[Update] Checking GitHub for latest updates..."
  OLD_HEAD="$(git rev-parse HEAD 2>/dev/null || true)"
  if git pull --ff-only; then
    NEW_HEAD="$(git rev-parse HEAD 2>/dev/null || true)"
  else
    echo "[Update] Warning: git pull failed (offline or local edits). Starting with current files."
  fi
  echo ""
fi

if [ ! -d ".venv" ]; then
  echo "Creating Python virtual environment (.venv)..."
  python3 -m venv .venv
  source .venv/bin/activate
  echo "Installing / verifying dependencies..."
  pip install -q --upgrade pip
  pip install -q -r requirements.txt
else
  source .venv/bin/activate
  if [ -n "$OLD_HEAD" ] && [ -n "$NEW_HEAD" ] && [ "$OLD_HEAD" != "$NEW_HEAD" ]; then
    if git diff --name-only "$OLD_HEAD" "$NEW_HEAD" | grep -q "requirements.txt"; then
      echo "[Update] requirements.txt changed — updating dependencies..."
      pip install -q -r requirements.txt
    fi
  fi
fi

echo ""
echo "Tip (MacBook Air MLX): Make sure your local model server is running, e.g.:"
echo "  ollama run gemma4:12b-mlx   (or: ollama serve)"
echo "  # or with mlx-lm:"
echo "  mlx_lm.server --model mlx-community/gemma-4-12b-it-4bit --port 8080"
echo ""

SERVER_EXIT=0
python main.py "$@" || SERVER_EXIT=$?

if [ "$SERVER_EXIT" -eq 42 ]; then
  echo ""
  echo "============================================================"
  echo "  [Reboot] Update & Reboot requested from UI."
  echo "  Pulling latest changes from GitHub and restarting..."
  echo "============================================================"
  echo ""
  sleep 1
  exec "$SCRIPT_DIR/start.sh" "$@"
fi

exit "$SERVER_EXIT"
