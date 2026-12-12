#!/usr/bin/env bash
# Starts llama-server tuned for lowest latency on a Raspberry Pi 5.
# It exposes an OpenAI-compatible API at http://127.0.0.1:8080/v1
set -euo pipefail

# Settings saved by "python3 tune.py --sweep --apply" (variables you pass yourself still win).
HERE="$(cd "$(dirname "$0")" && pwd)"
if [ -f "$HERE/tuning.env" ]; then
  while IFS='=' read -r k v; do
    case "$k" in ''|\#*) continue ;; esac
    [ -z "${!k:-}" ] && export "$k=$v"
  done < "$HERE/tuning.env"
fi

LLAMA_DIR="${LLAMA_DIR:-$HOME/llama.cpp}"
MODEL_PATH="${MODEL_PATH:-$HOME/models/current.gguf}"
THREADS="${THREADS:-4}"     # Pi 5 has 4 cores; run ./bench.sh - sometimes 3 is equal and runs cooler
CTX="${CTX:-2048}"          # small context = less RAM + faster; our prompts are ~400-700 tokens
PORT="${PORT:-8080}"

# Optional: lock CPU clocks at max so the first answer isn't slowed by frequency ramp-up.
if [ -w /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor ] || [ "$(id -u)" = 0 ]; then
  echo performance | tee /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor >/dev/null 2>&1 || true
fi

# -np 1            one request slot = all CPU + context for you (single user)
# --cache-reuse    reuse the KV cache of the fixed system prompt between questions (less prefill)
# --reasoning-budget 0   disable "thinking" mode: thinking tokens are the #1 latency killer
exec "$LLAMA_DIR/build/bin/llama-server" \
  -m "$MODEL_PATH" \
  --host 127.0.0.1 --port "$PORT" \
  -t "$THREADS" -c "$CTX" -np 1 \
  --cache-reuse 256 \
  --reasoning-budget 0 \
  --jinja
