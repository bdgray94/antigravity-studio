#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

if [ ! -d ".venv" ]; then
  echo "Creating Python virtual environment (.venv)..."
  python3 -m venv .venv
fi

source .venv/bin/activate

echo "Installing / verifying dependencies..."
pip install -q --upgrade pip
pip install -q -r requirements.txt

echo ""
echo "Tip (MacBook Air MLX): Make sure your local model server is running, e.g.:"
echo "  ollama run gemma4:12b-mlx   (or: ollama serve)"
echo "  # or with mlx-lm:"
echo "  mlx_lm.server --model mlx-community/gemma-4-12b-it-4bit --port 8080"
echo ""

python main.py "$@"
